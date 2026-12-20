"""Vector search over the whole erp catalogue.

One collection holds every ``dev_erp_reference`` row. Filters decide what comes back, and
SQLite/Fabric stays the source of truth. Only ``factory.py`` knows which store is in use, so
moving to Azure AI Search means adding that backend there. Generated data: ``data/vector_store/``.
"""
