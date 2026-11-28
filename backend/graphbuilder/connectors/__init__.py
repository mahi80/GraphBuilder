"""Connectors: scheduled sync from external systems (web, RSS, GitHub, Jira, Notion, WebDAV, S3) and a push API."""

# importing a connector module registers its kind; the order here is the order the UI lists them in
from . import web, rss, github, jira, notion, webdav, s3  # noqa: F401, I001, E402
