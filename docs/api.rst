API reference
=============

Client
------

.. autoclass:: pyentsog.EntsogClient
   :members:
   :undoc-members:
   :show-inheritance:

Cache
-----

.. data:: pyentsog.DEFAULT_CACHE_DIR

   Default ``cache_dir``: cache in ``~/.cache/pyentsog``.

   The home directory is resolved when the client is constructed, not at import.
   Pass ``cache_dir=None`` (or ``""``) instead to turn the on-disk cache off.
   The sentinel comes from `wrapkit <https://github.com/hmorao95/wrapkit>`_.

Datasets
--------

.. autoclass:: pyentsog.Dataset
   :no-members:

``pyentsog.DATASETS`` maps ``operational`` (point data, ``operationaldatas``)
and ``aggregated`` (zone data, ``aggregateddata``) to their
:class:`~pyentsog.Dataset`; the writers, :meth:`~pyentsog.EntsogClient.update_csv`
and :meth:`~pyentsog.EntsogClient.new_observations` take these keys.

Indicators
----------

.. data:: pyentsog.INDICATORS

   The point indicators of ``operationaldatas``, spelled as the API expects:
   flows, capacities, interruptions, gas quality and CMP.

.. data:: pyentsog.CAPACITY_INDICATORS

   The firm and interruptible technical, booked and available capacities.

.. data:: pyentsog.ZONE_INDICATORS

   The balancing-zone indicators of ``aggregateddata``: ``Physical Flow``,
   ``Nomination/Renomination`` and ``Allocation``.

Constants
---------

.. data:: pyentsog.BASE_URL

   Root of the API, ``https://transparency.entsog.eu/api/v1``.

Command line
------------

.. autofunction:: pyentsog.main
