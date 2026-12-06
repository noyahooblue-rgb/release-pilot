"""Read-only Asset Platform adapter with external YAML selector config (P1-05).

Strictly read-only (GET + POST /login only, R1). All page selectors are loaded
from an external YAML configuration file so site changes require zero code edits
(R2 / R3 / R9).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import httpx
import yaml
from bs4 import BeautifulSoup, Tag


class AssetPlatformError(RuntimeError):
    """Base error for asset platform operations."""


class AssetAuthError(AssetPlatformError):
    """Raised when asset platform authentication fails (401)."""


class AssetTimeoutError(AssetPlatformError):
    """Raised when asset platform requests time out."""


class AssetPageChangedError(AssetPlatformError):
    """Raised when an expected page selector is missing (DOM changed)."""

    def __init__(
        self,
        message: str,
        *,
        missing_selector: str,
        order_no: str = "",
        snapshot_file: str = "",
    ) -> None:
        super().__init__(message)
        self.missing_selector = missing_selector
        self.order_no = order_no
        self.snapshot_file = snapshot_file


@dataclass(frozen=True)
class AssetSelectors:
    login_form: str
    username_input: str
    password_input: str
    submit_button: str
    release_list_table: str
    order_link: str
    next_page: str
    order_title: str
    order_version: str
    entries_table: str
    entry_row: str
    col_module: str
    col_repo: str
    col_branch: str
    col_commit: str
    col_manual: str
    col_sql: str
    sql_true_values: tuple[str, ...] = ("是", "true", "1", "yes")


REQUIRED_SELECTOR_KEYS: tuple[str, ...] = (
    "login_form",
    "username_input",
    "password_input",
    "submit_button",
    "release_list_table",
    "order_link",
    "next_page",
    "order_title",
    "order_version",
    "entries_table",
    "entry_row",
    "col_module",
    "col_repo",
    "col_branch",
    "col_commit",
    "col_manual",
    "col_sql",
)


def load_selectors(path: Path | str) -> AssetSelectors:
    """Load external YAML selector configuration."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("selector config must be a YAML mapping")
    section = raw.get("selectors", raw)
    if not isinstance(section, dict):
        raise ValueError("selectors section must be a mapping")
    missing = [k for k in REQUIRED_SELECTOR_KEYS if not str(section.get(k, "")).strip()]
    if missing:
        raise ValueError(f"missing required selectors: {', '.join(missing)}")
    true_vals = tuple(
        str(v).strip().lower()
        for v in section.get("sql_true_values", ["是", "true", "1", "yes"])
    )
    return AssetSelectors(
        login_form=str(section["login_form"]),
        username_input=str(section["username_input"]),
        password_input=str(section["password_input"]),
        submit_button=str(section["submit_button"]),
        release_list_table=str(section["release_list_table"]),
        order_link=str(section["order_link"]),
        next_page=str(section["next_page"]),
        order_title=str(section["order_title"]),
        order_version=str(section["order_version"]),
        entries_table=str(section["entries_table"]),
        entry_row=str(section["entry_row"]),
        col_module=str(section["col_module"]),
        col_repo=str(section["col_repo"]),
        col_branch=str(section["col_branch"]),
        col_commit=str(section["col_commit"]),
        col_manual=str(section["col_manual"]),
        col_sql=str(section["col_sql"]),
        sql_true_values=true_vals,
    )


@dataclass(frozen=True)
class RawOrderEntry:
    order_no: str
    version_name: str
    module: str
    repo: str
    branch: str
    commit: str
    manual_path: str
    sql_flag: bool


@dataclass(frozen=True)
class ScrapedOrder:
    order_no: str
    version_name: str
    entries: list[RawOrderEntry]


def _save_snapshot(evidence_dir: Path | None, filename: str, content: str) -> str:
    """Persist an HTML snapshot under evidence_dir and return only its basename (R6)."""
    if evidence_dir is None:
        return ""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name
    (evidence_dir / safe_name).write_text(content, encoding="utf-8")
    return safe_name


def _cell_text(
    row: Tag,
    selector: str,
    *,
    order_no: str,
    html: str,
    evidence_dir: Path | None,
) -> str:
    el = row.select_one(selector)
    if el is None:
        snap = _save_snapshot(evidence_dir, f"page_changed_{order_no or 'list'}.html", html)
        raise AssetPageChangedError(
            f"页面结构变化：未找到列选择器 {selector}",
            missing_selector=selector,
            order_no=order_no,
            snapshot_file=snap,
        )
    return el.get_text(strip=True)


class AssetPlatformClient:
    """Read-only scraper for the Asset Platform driven by external YAML selectors."""

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        password: str,
        selectors: AssetSelectors,
        timeout_sec: float = 10.0,
        max_pages: int = 50,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._selectors = selectors
        self._timeout_sec = timeout_sec
        self._max_pages = max_pages

    def collect_orders(
        self,
        *,
        target_orders: list[str] | None = None,
        evidence_dir: Path | None = None,
    ) -> list[ScrapedOrder]:
        """Log in, paginate through /releases, and scrape detail tables (read-only)."""
        try:
            with httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout_sec,
                follow_redirects=True,
            ) as client:
                self._login(client, evidence_dir=evidence_dir)
                order_links = self._list_order_links(client, evidence_dir=evidence_dir)
                if target_orders is not None:
                    wanted = set(target_orders)
                    order_links = [(oid, href) for oid, href in order_links if oid in wanted]
                results: list[ScrapedOrder] = []
                for oid, href in order_links:
                    results.append(
                        self._scrape_order_detail(client, oid, href, evidence_dir=evidence_dir)
                    )
                return results
        except httpx.TimeoutException as exc:
            raise AssetTimeoutError("资产平台访问超时，请稍后重试") from exc

    def _login(self, client: httpx.Client, *, evidence_dir: Path | None) -> None:
        page_resp = client.get("/login")
        if page_resp.status_code >= 400:
            raise AssetPlatformError(f"无法打开登录页（HTTP {page_resp.status_code}）")
        soup = BeautifulSoup(page_resp.text, "html.parser")
        for sel in (
            self._selectors.login_form,
            self._selectors.username_input,
            self._selectors.password_input,
            self._selectors.submit_button,
        ):
            if soup.select_one(sel) is None:
                snap = _save_snapshot(evidence_dir, "page_changed_login.html", page_resp.text)
                raise AssetPageChangedError(
                    f"登录页面结构变化：未找到选择器 {sel}",
                    missing_selector=sel,
                    order_no="login",
                    snapshot_file=snap,
                )

        user_el = soup.select_one(self._selectors.username_input)
        pass_el = soup.select_one(self._selectors.password_input)
        user_field = str(user_el.get("name", "username")) if user_el else "username"
        pass_field = str(pass_el.get("name", "password")) if pass_el else "password"

        resp = client.post(
            "/login",
            data={user_field: self._username, pass_field: self._password},
        )
        if resp.status_code == 401:
            raise AssetAuthError("资产平台登录失败，请检查账号凭据是否有效")
        if resp.status_code >= 400:
            raise AssetPlatformError(f"资产平台登录异常（HTTP {resp.status_code}）")

    def _list_order_links(
        self,
        client: httpx.Client,
        *,
        evidence_dir: Path | None,
    ) -> list[tuple[str, str]]:
        seen_urls: set[str] = set()
        found: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        next_url: str | None = "/releases"

        pages = 0
        while next_url and next_url not in seen_urls and pages < self._max_pages:
            seen_urls.add(next_url)
            pages += 1
            resp = client.get(next_url)
            if resp.status_code == 401:
                raise AssetAuthError("资产平台会话失效，请重新认证")
            if resp.status_code >= 400:
                raise AssetPlatformError(f"读取发版单列表失败（HTTP {resp.status_code}）")

            soup = BeautifulSoup(resp.text, "html.parser")
            if soup.select_one(self._selectors.release_list_table) is None:
                snap = _save_snapshot(evidence_dir, f"page_changed_list_p{pages}.html", resp.text)
                raise AssetPageChangedError(
                    f"发版单列表页面结构变化：未找到选择器 {self._selectors.release_list_table}",
                    missing_selector=self._selectors.release_list_table,
                    order_no="list",
                    snapshot_file=snap,
                )

            for link in soup.select(self._selectors.order_link):
                oid = link.get_text(strip=True)
                href = str(link.get("href", "")).strip()
                if oid and href and oid not in seen_ids:
                    seen_ids.add(oid)
                    found.append((oid, href))

            nxt = soup.select_one(self._selectors.next_page)
            if nxt is not None and nxt.get("href"):
                next_url = urljoin(next_url, str(nxt.get("href")))
            else:
                next_url = None
        return found

    def _scrape_order_detail(
        self,
        client: httpx.Client,
        order_no: str,
        href: str,
        *,
        evidence_dir: Path | None,
    ) -> ScrapedOrder:
        resp = client.get(href)
        if resp.status_code == 401:
            raise AssetAuthError("资产平台会话失效，请重新认证")
        if resp.status_code >= 400:
            raise AssetPlatformError(f"读取发版单 {order_no} 失败（HTTP {resp.status_code}）")

        html = resp.text
        soup = BeautifulSoup(html, "html.parser")
        table = soup.select_one(self._selectors.entries_table)
        if table is None:
            snap = _save_snapshot(evidence_dir, f"page_changed_{order_no}.html", html)
            raise AssetPageChangedError(
                f"发版单 {order_no} 页面结构变化：未找到明细表 {self._selectors.entries_table}",
                missing_selector=self._selectors.entries_table,
                order_no=order_no,
                snapshot_file=snap,
            )

        ver_el = soup.select_one(self._selectors.order_version)
        version_name = ver_el.get_text(strip=True) if ver_el else ""

        entries: list[RawOrderEntry] = []
        for row in table.select(self._selectors.entry_row):
            module = _cell_text(
                row, self._selectors.col_module, order_no=order_no, html=html, evidence_dir=evidence_dir
            )
            repo = _cell_text(
                row, self._selectors.col_repo, order_no=order_no, html=html, evidence_dir=evidence_dir
            )
            branch = _cell_text(
                row, self._selectors.col_branch, order_no=order_no, html=html, evidence_dir=evidence_dir
            )
            commit = _cell_text(
                row, self._selectors.col_commit, order_no=order_no, html=html, evidence_dir=evidence_dir
            )
            manual_path = _cell_text(
                row, self._selectors.col_manual, order_no=order_no, html=html, evidence_dir=evidence_dir
            )
            sql_raw = _cell_text(
                row, self._selectors.col_sql, order_no=order_no, html=html, evidence_dir=evidence_dir
            )
            sql_flag = sql_raw.strip().lower() in self._selectors.sql_true_values
            entries.append(
                RawOrderEntry(
                    order_no=order_no,
                    version_name=version_name,
                    module=module,
                    repo=repo,
                    branch=branch,
                    commit=commit,
                    manual_path=manual_path,
                    sql_flag=sql_flag,
                )
            )

        return ScrapedOrder(order_no=order_no, version_name=version_name, entries=entries)
