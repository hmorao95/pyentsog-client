API reference
=============

Client
------

.. autoclass:: pyentsog.EntsogClient
   :members:
   :undoc-members:
   :show-inheritance:
   :exclude-members: distribution, project_url, default_base_url,
      default_timeout, rate_limit, default_rate, throttle_key, retry_policy,
      logger, error_class, key_env, key_params, key_required,
      key_header, missing_key_message, response_encoding, default_cache_ttl,
      force_user_agent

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
