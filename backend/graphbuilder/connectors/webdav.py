"""WebDAV folders (Nextcloud, ownCloud, SharePoint-on-prem, Apache mod_dav ...): PROPFIND listing + GET."""

from __future__ import annotations

import base64
import datetime as dt
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .base import (
    Connector,
    ConnectorError,
    Field,
    Item,
    child_text,
    fetch,
    glob_match,
    item_limit,
    local,
    parse_time,
    register,
    safe_xml,
    secret,
)

PROPFIND = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/>'
            b"<d:getetag/><d:getlastmodified/><d:getcontentlength/><d:displayname/></d:prop></d:propfind>")
MAX_FOLDERS = 2000


@register
class WebDavConnector(Connector):
    kind = "webdav"
    label = "WebDAV folder"
    description = "Every file in a WebDAV folder and its sub-folders (Nextcloud, ownCloud and others)."
    fields = [
        Field("url", "Folder address", "url", required=True,
              help="For Nextcloud: https://HOST/remote.php/dav/files/USER/Folder/"),
        Field("include", "File patterns", "list", help="Globs relative to the folder, e.g. **/*.pdf. Empty = every file."),
        Field("max_depth", "Folder depth", "number", default=10, help="How many levels of sub-folders to walk."),
        Field("user_env", "User name variable", secret_env=True, help="Variable holding the user name."),
        Field("password_env", "Password variable", secret_env=True, help="Variable holding the password or app password."),
    ]

    def list_items(self, config: dict[str, Any], since: dt.datetime | None,
                   client: httpx.Client | None = None) -> Iterable[Item]:
        user, password = secret(config, "user_env"), secret(config, "password_env")
        auth = ({"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}
                if user or password else {})
        root = config["url"].rstrip("/") + "/"
        root_path, host = unquote(urlsplit(root).path), urlsplit(root).netloc
        limit, max_depth, n = item_limit(config), int(config.get("max_depth") or 10), 0
        todo, seen = [(root, 0)], set()
        while todo and len(seen) < MAX_FOLDERS:
            folder, depth = todo.pop(0)
            if folder in seen:
                continue
            seen.add(folder)
            r = fetch(client, "PROPFIND", folder, headers={**auth, "Depth": "1", "Content-Type": "application/xml"},
                      content=PROPFIND, expect=(207, 200), what=f"the WebDAV folder {unquote(urlsplit(folder).path)}")
            for resp in safe_xml(r.content, "WebDAV listing"):
                if local(resp.tag) != "response":
                    continue
                href = urljoin(folder, child_text(resp, "href"))
                path = unquote(urlsplit(href).path)
                if urlsplit(href).netloc != host or not path.startswith(root_path):
                    continue                                 # never leave the configured folder
                props = {local(p.tag): p for ps in resp.iter() if local(ps.tag) == "prop" for p in ps}
                is_dir = "resourcetype" in props and any(local(c.tag) == "collection" for c in props["resourcetype"])
                if is_dir:
                    sub = href.rstrip("/") + "/"
                    if sub != folder and depth < max_depth:
                        todo.append((sub, depth + 1))
                    continue
                rel = path[len(root_path):]
                if not rel or not glob_match(rel, config.get("include")):
                    continue
                if n >= limit:
                    return
                n += 1

                def text(name: str, props=props) -> str:
                    return (props[name].text or "").strip() if name in props else ""

                modified = text("getlastmodified")
                yield Item(external_id=rel, title=text("displayname") or rel.rsplit("/", 1)[-1], url=href, filename=rel,
                           updated_at=parse_time(modified),
                           version=text("getetag") or f"{modified}/{text('getcontentlength')}".strip("/"),
                           load=lambda h=href: fetch(client, "GET", h, headers=auth, what=f"the file {h}").content)
        if todo:
            raise ConnectorError(f"the folder has more than {MAX_FOLDERS} sub-folders", "Point the connector at a sub-folder.")
