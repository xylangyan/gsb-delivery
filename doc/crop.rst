.. currentmodule:: h5netcdf

.. _crop:

#######################
Sparse cropping (handoff)
#######################

The :mod:`h5netcdf.crop` module produces a cropped subset of a netCDF4/HDF5
file that can be reopened directly with :class:`h5netcdf.File`.  It is designed
for handing over a "short scroll" cut from a large, compressed spectral file
without aliasing objects by name or reading more than the requested window.

Use :func:`crop_to_netcdf` to create a short scroll and :func:`verify_crop` to
reopen it and audit every HDF5 reference against the stored provenance.

Guarantees
----------

* **Verifiable provenance.** Every retained variable records its source HDF5
  path (``h5netcdf_source_path``) and the source indices that produced it
  (``h5netcdf_source_indices``).  Dimension scales carry the same records.
* **References point to real destination objects.** Dimension scales are
  rebuilt against datasets inside the short scroll; raw HDF5 references are
  never copied.  Same-named scales stay distinct objects, never aliases.
  Reference-typed attributes that cannot be remapped are dropped and recorded
  in ``h5netcdf_skipped_ref_attrs`` instead of pointing at a same-named object.
* **Partial annotation handoff.** An :class:`Annotation` crossing the crop or
  an authorization boundary is reopened only for the intersecting region for
  which evidence exists.  The denied remainder and its reasons remain
  queryable through :func:`get_denials` and the publish manifest; a denied
  annotation never leaves an empty region reference.
* **Explicit, resumable publish result.** Each edition has a stable
  ``publish_id`` and is marked either ``published`` or ``interrupted``.
  Re-running with the same id and crop plan resumes the edition and increments
  the attempt counter; a mismatched id or plan raises
  :class:`PublishConflict`.
* **Bounded I/O and memory.** Only the compressed chunks hit by the selection
  are read.  Source reads stay within twice the total size of those chunks
  plus a fixed metadata allowance, and no read buffer exceeds
  ``memory_limit_bytes`` (default 48 MiB).

Example
-------

.. code-block:: python

    from h5netcdf.crop import Annotation, crop_to_netcdf, verify_crop

    report = crop_to_netcdf(
        "spectrum.nc",
        "short.nc",
        selection={"x": slice(100, 110), "y": [5, 20, 21]},
        annotations=[
            Annotation(
                "field-note",
                "/spectrum",
                {"x": slice(100, 108), "y": slice(20, 40)},
                origin="team-9",
            )
        ],
        authorization={"x": slice(0, 200)},
    )

    assert report.ok
    assert report.within_read_budget()

    verification = verify_crop("short.nc", source="spectrum.nc")
    verification.raise_if_invalid()

Interrupting and resuming
-------------------------

Pass a ``progress_hook`` and raise :class:`InterruptCrop` to stop after a
chosen variable.  The partial edition is flushed with an ``interrupted``
status and can be completed by calling :func:`crop_to_netcdf` again with the
same source, destination and selection.

Reference
---------

.. autosummary::
   :toctree: generated/

   Annotation
   CropReport
   VerificationReport
   CropError
   InterruptCrop
   PublishConflict
   crop_to_netcdf
   verify_crop
   get_denials
