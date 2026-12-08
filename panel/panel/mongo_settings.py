"""Mongo connection settings shared by the panel and the policy publisher.

The publisher runs under systemd, outside uWSGI, so it cannot import the panel
package just to learn the host name.
"""

MONGODB_HOST = "localhost:27017"
MONGODB_USER = "root"
MONGODB_DB_NAME = "panel"
