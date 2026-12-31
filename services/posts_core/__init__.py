"""posts-core: the half of the split that still owns Postgres and the
social graph (see src/echo/models.py's Follow). `relay.py` is the
producer side of the `timeline:writes` saga -- see its module docstring.
"""
