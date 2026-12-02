|:package:| Volumes
============================================

Plan sparse deliveries from a binary tree. A volume is rooted at an approved
original node; its root is slot 1, left children are `2 * parent`, and right
children are `2 * parent + 1`. Only requested parts and their connector nodes are
recorded, so empty slots stay empty.

.. automodule:: bigtree.binarytree.volumes
   :members:
   :show-inheritance:
