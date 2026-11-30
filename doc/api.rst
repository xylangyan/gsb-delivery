.. currentmodule:: h5netcdf

.. _api:

#################
New API reference
#################

This page provides an auto-generated summary of h5netcdf's new API.

.. autosummary::
   :toctree: generated/

   File
   File.create_group
   File.create_variable
   File.resize_dimension
   Group
   Dimension
   Variable
   CompoundType
   EnumType
   VLType

Enum conversion
---------------

Controlled-vocabulary conversion of enum variables using an approved
catalogue of target codes.

.. autosummary::
   :toctree: generated/

   h5netcdf.enumconv.EnumCatalogue
   h5netcdf.enumconv.EnumConversion
   h5netcdf.enumconv.EnumTypeKey
   h5netcdf.enumconv.UnapprovedSymbol
   h5netcdf.enumconv.ConversionReport
   h5netcdf.enumconv.convert_file
   h5netcdf.enumconv.convert_enum_variable
   h5netcdf.enumconv.select_integer_dtype
