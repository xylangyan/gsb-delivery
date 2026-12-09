API
====

.. _style:

拼音风格
-----------

.. autoclass:: pypinyin.Style
   :members:
   :undoc-members:
   :member-order: bysource


.. _core_api:

核心 API
-------------

.. autofunction:: pypinyin.pinyin

.. autofunction:: pypinyin.lazy_pinyin

.. autofunction:: pypinyin.load_single_dict

.. autofunction:: pypinyin.load_phrases_dict

.. autofunction:: pypinyin.slug

.. _convert_style:


注册新的拼音风格
-----------------

.. autofunction:: pypinyin.style.register


.. _seg:


.. _permission:


语境化读音许可
--------------

许可按词段生效，记录原始字位、确切词段和该处采用的读音及其来处。
整词许可优先于较短词段（含单字许可），未命中许可时回退到内置拼音库。

.. autoclass:: pypinyin.permission.PermissionVersion
   :members:
   :undoc-members:
   :member-order: bysource

.. autoclass:: pypinyin.permission.ReadingPermission
   :members:
   :undoc-members:
   :member-order: bysource

.. autofunction:: pypinyin.permission.permitted_pinyin

.. autofunction:: pypinyin.permission.permitted_lazy_pinyin


.. _#27: https://github.com/mozillazg/python-pinyin/issues/27


.. _exceptions:


异常
-----------------

.. autoclass:: pypinyin.exceptions.PinyinNotFoundException
   :members:
   :undoc-members:
   :member-order: bysource
