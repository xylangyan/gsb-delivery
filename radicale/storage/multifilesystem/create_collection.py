# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2014 Jean-Marc Martins
# Copyright © 2012-2017 Guillaume Ayoub
# Copyright © 2017-2021 Unrud <unrud@outlook.com>
# Copyright © 2024-2025 Peter Bieringer <pb@bieringer.de>
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

import os
import shutil
from tempfile import TemporaryDirectory
from typing import Dict, Iterable, List, Optional, Tuple, cast

import radicale.item as radicale_item
from radicale import pathutils
from radicale.log import logger
from radicale.storage import multifilesystem
from radicale.storage.multifilesystem.base import StorageBase


class StoragePartCreateCollection(StorageBase):

    def _discover_existing_items_pre_overwrite(self,
                                               tmp_collection: "multifilesystem.Collection",
                                               dst_path: str) -> Tuple[Dict[str, radicale_item.Item], List[str]]:
        """Discover existing items in the collection before overwriting them."""
        existing_items = {}
        new_item_hrefs = []

        existing_collection = self._collection_class(
            cast(multifilesystem.Storage, self),
            pathutils.unstrip_path(dst_path, True))
        existing_item_hrefs = set(existing_collection._list())
        tmp_collection_hrefs = set(tmp_collection._list())
        for item_href in tmp_collection_hrefs:
            if item_href not in existing_item_hrefs:
                # Item in temporary collection does not exist in the existing collection (is new)
                new_item_hrefs.append(item_href)
                continue
            # Item exists in both collections, grab the existing item for reference
            try:
                item = existing_collection._get(item_href, verify_href=False)
                if item is not None:
                    existing_items[item_href] = item
            except Exception:
                # TODO: Log exception?
                continue

        return existing_items, new_item_hrefs

    def _carry_collection_cache(self,
                                dst_path: str,
                                old_filesystem_path: str,
                                new_filesystem_path: str) -> None:
        """Carry cache state over a whole-collection replacement.

        The replacement swaps in a fresh directory, which would otherwise
        discard the history and sync tokens of the collection it replaces.
        Keeping them lets a client that synced before the upload receive
        only the items that changed instead of a forced full resync.
        """
        # The replacement already wrote an item cache for every stored item.
        for subfolder in ("sync-token", "history"):
            source = self._get_collection_cache_subfolder(
                old_filesystem_path, ".Radicale.cache", subfolder)
            target = self._get_collection_cache_subfolder(
                new_filesystem_path, ".Radicale.cache", subfolder)
            if (not os.path.isdir(source) or
                    os.path.abspath(source) == os.path.abspath(target)):
                continue
            shutil.copytree(source, target, dirs_exist_ok=True)

    def create_collection(self, href: str,
                          items: Optional[Iterable[radicale_item.Item]] = None,
                          props=None) -> Tuple["multifilesystem.Collection", Dict[str, radicale_item.Item], List[str]]:
        folder = self._get_collection_root_folder()

        # Path should already be sanitized
        sane_path = pathutils.strip_path(href)
        filesystem_path = pathutils.path_to_filesystem(folder, sane_path, self._is_collision_free)
        logger.debug("Create collection: %r", filesystem_path)

        if not props:
            self._makedirs_synced(filesystem_path)
            return self._collection_class(
                cast(multifilesystem.Storage, self),
                pathutils.unstrip_path(sane_path, True)), {}, []

        parent_dir = os.path.dirname(filesystem_path)
        self._makedirs_synced(parent_dir)

        replaced_items: Dict[str, radicale_item.Item] = {}
        new_item_hrefs: List[str] = []

        # Create a temporary directory with an unsafe name
        try:
            with TemporaryDirectory(prefix=".Radicale.tmp-", dir=parent_dir
                                    ) as tmp_dir:
                # The temporary directory itself can't be renamed
                tmp_filesystem_path = os.path.join(tmp_dir, "collection")
                os.makedirs(tmp_filesystem_path)
                col = self._collection_class(
                    cast(multifilesystem.Storage, self),
                    pathutils.unstrip_path(sane_path, True),
                    filesystem_path=tmp_filesystem_path)
                col.set_meta(props)
                if items is not None:
                    if props.get("tag") == "VCALENDAR":
                        col._upload_all_nonatomic(items, suffix=".ics")
                    elif props.get("tag") == "VADDRESSBOOK":
                        col._upload_all_nonatomic(items, suffix=".vcf")

                if os.path.lexists(filesystem_path):
                    replaced_items, new_item_hrefs = self._discover_existing_items_pre_overwrite(
                        tmp_collection=col,
                        dst_path=sane_path)
                    old_collection = self._collection_class(
                        cast(multifilesystem.Storage, self),
                        pathutils.unstrip_path(sane_path, True))
                    old_hrefs = set(old_collection._list())
                    new_hrefs = set(col._list())
                    # Record the removed items as deleted before the exchange
                    # moves the old cache out of reach of the storage path.
                    try:
                        for href in old_hrefs - new_hrefs:
                            old_collection._update_history_etag(href, None)
                    except OSError as e:
                        logger.warning(
                            "Failed to record deleted items of collection "
                            "%r: %s", sane_path, e)
                    pathutils.rename_exchange(tmp_filesystem_path, filesystem_path)
                    # After the exchange the previous collection is the
                    # temporary directory and the replacement is in place.
                    try:
                        self._carry_collection_cache(
                            sane_path, tmp_filesystem_path, filesystem_path)
                    except (OSError, shutil.Error) as e:
                        # The data is already stored. A cache problem must
                        # not turn the upload into a failure.
                        logger.warning(
                            "Failed to carry over cache state of collection "
                            "%r: %s", sane_path, e)
                else:
                    # If the destination path does not exist, obviously all items are new
                    new_item_hrefs = list(col._list())
                    os.rename(tmp_filesystem_path, filesystem_path)
                self._sync_directory(parent_dir)
        except Exception as e:
            raise ValueError("Failed to create collection %r as %r %s" %
                             (href, filesystem_path, e)) from e

        # TODO: Return new-old pairs and just-new items (new vs updated)
        return self._collection_class(
            cast(multifilesystem.Storage, self),
            pathutils.unstrip_path(sane_path, True)), replaced_items, new_item_hrefs
