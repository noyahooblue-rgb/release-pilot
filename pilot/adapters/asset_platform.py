"""Read-only Playwright browser Asset Platform adapter with external YAML selectors (P1-05).

Strictly read-only (GET/HEAD/OPTIONS everywhere + POST /login only, enforced at
the Playwright network route level, R1). All page selectors are loaded from an
external YAML configuration file so site DOM changes require zero code edits
(R2 / R3 / R9).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import yaml
from playwright.sync_api import (
    BrowserContext,
    Page,
    Route,
    sync_playwright,
)
from playwright.sync_api import (
    TimeoutError as PlaywrightTimeoutError,
)

ALLOWED_READONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class AssetPlatformError(RuntimeError):
    """Base error for asset platform operations."""


class AssetAuthError(AssetPlatformError):
    """Raised when asset platform authentication fails (401)."""


class AssetTimeoutError(AssetPlatformError):
    """Raised when asset platform browser navigation or requests time out."""


class AssetReadonlyViolationError(AssetPlatformError):
    """Raised when a disallowed write request is intercepted by the R1 route guard."""


class AssetPageChangedError(AssetPlatformError):
    """Raised when an expected page selector is missing (DOM changed)."""

    def __init__(
        self,
        message: str,
        *,
        missing_selector: str,
        order_no: str = "",
        snapshot_file: str = "",
        screenshot_file: str = "",
    ) -> None:
        super().__init__(message)
        self.missing_selector = missing_selector
        self.order_no = order_no
        self.snapshot_file = snapshot_file
        self.screenshot_file = screenshot_file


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


def _save_evidence(
    page: Page,
    evidence_dir: Path | None,
    stem: str,
) -> tuple[str, str]:
    """Persist HTML snapshot and PNG screenshot under evidence_dir, returning basenames only (R6)."""
    if evidence_dir is None:
        return "", ""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = Path(stem).name
    html_name = f"{safe_stem}.html"
    png_name = f"{safe_stem}.png"
    (evidence_dir / html_name).write_text(page.content(), encoding="utf-8")
    try:
        page.screenshot(path=str(evidence_dir / png_name), full_page=True)
    except Exception:
        png_name = ""
    return html_name, png_name


def is_readonly_request_allowed(method: str, url: str, *, login_path: str = "/login") -> bool:
    """R1 allowlist: GET/HEAD/OPTIONS everywhere, plus POST strictly to the login path."""
    upper = method.upper()
    if upper in ALLOWED_READONLY_METHODS:
        return True
    if upper == "POST":
        parsed = urlparse(url)
        norm_path = parsed.path.rstrip("/") or "/"
        norm_login = login_path.rstrip("/") or "/"
        return norm_path == norm_login
    return False


class AssetPlatformClient:
    """Read-only Playwright browser scraper for the Asset Platform driven by external YAML selectors."""

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        password: str,
        selectors: AssetSelectors,
        timeout_sec: float = 15.0,
        max_pages: int = 50,
        headless: bool = True,
        login_path: str = "/login",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._selectors = selectors
        self._timeout_sec = timeout_sec
        self._max_pages = max_pages
        self._headless = headless
        self._login_path = login_path
        self.blocked_requests: list[dict[str, str]] = []

    @property
    def _timeout_ms(self) -> float:
        return max(50.0, self._timeout_sec * 1000.0)

    def _install_readonly_route_guard(self, context: BrowserContext) -> None:
        """Install R1 network-level route guard blocking any write request outside POST /login."""

        def _handle_route(route: Route) -> None:
            req = route.request
            if is_readonly_request_allowed(req.method, req.url, login_path=self._login_path):
                route.continue_()
            else:
                self.blocked_requests.append({"method": req.method.upper(), "url": req.url})
                route.abort("blockedbyclient")

        context.route("**/*", _handle_route)

    def collect_orders(
        self,
        *,
        target_orders: list[str] | None = None,
        evidence_dir: Path | None = None,
    ) -> list[ScrapedOrder]:
        """Launch headless Chromium, log in, paginate /releases, and scrape detail tables (read-only)."""
        self.blocked_requests = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=self._headless)
                try:
                    context = browser.new_context(viewport={"width": 1280, "height": 800})
                    self._install_readonly_route_guard(context)
                    page = context.new_page()
                    page.set_default_timeout(self._timeout_ms)
                    page.set_default_navigation_timeout(self._timeout_ms)

                    self._login(page, evidence_dir=evidence_dir)
                    order_links = self._list_order_links(page, evidence_dir=evidence_dir)
                    if target_orders is not None:
                        wanted = set(target_orders)
                        order_links = [(oid, href) for oid, href in order_links if oid in wanted]
                    results: list[ScrapedOrder] = []
                    for oid, href in order_links:
                        results.append(
                            self._scrape_order_detail(page, oid, href, evidence_dir=evidence_dir)
                        )
                    return results
                finally:
                    browser.close()
        except PlaywrightTimeoutError as exc:
            raise AssetTimeoutError("资产平台访问超时，请稍后重试") from exc

    def _goto_checked(self, page: Page, path_or_url: str, *, context_label: str) -> None:
        target = urljoin(f"{self._base_url}/", path_or_url.lstrip("/"))
        resp = page.goto(target, wait_until="networkidle", timeout=self._timeout_ms)
        if resp is None:
            raise AssetPlatformError(f"无法打开{context_label}（无响应）")
        if resp.status == 401:
            raise AssetAuthError("资产平台会话失效，请重新认证")
        if resp.status >= 400:
            raise AssetPlatformError(f"读取{context_label}失败（HTTP {resp.status}）")

    def _login(self, page: Page, *, evidence_dir: Path | None) -> None:
        login_url = urljoin(f"{self._base_url}/", self._login_path.lstrip("/"))
        resp = page.goto(login_url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        if resp is None or resp.status >= 400:
            code = resp.status if resp else 0
            raise AssetPlatformError(f"无法打开登录页（HTTP {code}）")

        for sel in (
            self._selectors.login_form,
            self._selectors.username_input,
            self._selectors.password_input,
            self._selectors.submit_button,
        ):
            if page.locator(sel).count() == 0:
                html_snap, png_snap = _save_evidence(page, evidence_dir, "page_changed_login")
                raise AssetPageChangedError(
                    f"登录页面结构变化：未找到选择器 {sel}",
                    missing_selector=sel,
                    order_no="login",
                    snapshot_file=html_snap,
                    screenshot_file=png_snap,
                )

        page.fill(self._selectors.username_input, self._username)
        page.fill(self._selectors.password_input, self._password)

        login_status: dict[str, int] = {}

        def _capture_login_response(r: Any) -> None:
            if r.request.method.upper() == "POST" and urlparse(r.url).path.rstrip("/") == self._login_path.rstrip("/"):
                login_status["code"] = int(r.status)

        page.on("response", _capture_login_response)
        try:
            with page.expect_navigation(wait_until="networkidle", timeout=self._timeout_ms):
                page.click(self._selectors.submit_button)
        finally:
            page.remove_listener("response", _capture_login_response)

        code = login_status.get("code", 200)
        if code == 401:
            raise AssetAuthError("资产平台登录失败，请检查账号凭据是否有效")
        if code >= 400:
            raise AssetPlatformError(f"资产平台登录异常（HTTP {code}）")

    def _list_order_links(
        self,
        page: Page,
        *,
        evidence_dir: Path | None,
    ) -> list[tuple[str, str]]:
        seen_urls: set[str] = set()
        found: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        next_url: str | None = "/releases"
        selector_wait_ms = min(1500.0, self._timeout_ms)

        pages = 0
        while next_url and next_url not in seen_urls and pages < self._max_pages:
            seen_urls.add(next_url)
            pages += 1
            # First page may already be loaded right after login redirect; reload explicitly
            # when not already on that exact path+query so audit & JS render are deterministic.
            cur_parsed = urlparse(page.url)
            cur_rel = cur_parsed.path + (f"?{cur_parsed.query}" if cur_parsed.query else "")
            if pages > 1 or cur_rel != next_url:
                self._goto_checked(page, next_url, context_label="发版单列表")

            try:
                page.wait_for_selector(self._selectors.release_list_table, timeout=selector_wait_ms)
            except PlaywrightTimeoutError as exc:
                html_snap, png_snap = _save_evidence(page, evidence_dir, f"page_changed_list_p{pages}")
                raise AssetPageChangedError(
                    f"发版单列表页面结构变化：未找到选择器 {self._selectors.release_list_table}",
                    missing_selector=self._selectors.release_list_table,
                    order_no="list",
                    snapshot_file=html_snap,
                    screenshot_file=png_snap,
                ) from exc

            links = page.locator(self._selectors.order_link)
            for idx in range(links.count()):
                el = links.nth(idx)
                oid = (el.inner_text() or "").strip()
                href = (el.get_attribute("href") or "").strip()
                if oid and href and oid not in seen_ids:
                    seen_ids.add(oid)
                    found.append((oid, href))

            nxt = page.locator(self._selectors.next_page)
            if nxt.count() > 0:
                nxt_href = (nxt.first.get_attribute("href") or "").strip()
                next_url = urljoin(next_url, nxt_href) if nxt_href else None
            else:
                next_url = None

        return found

    def _scrape_order_detail(
        self,
        page: Page,
        order_no: str,
        href: str,
        *,
        evidence_dir: Path | None,
    ) -> ScrapedOrder:
        self._goto_checked(page, href, context_label=f"发版单 {order_no}")
        selector_wait_ms = min(1500.0, self._timeout_ms)

        try:
            page.wait_for_selector(self._selectors.entries_table, timeout=selector_wait_ms)
        except PlaywrightTimeoutError as exc:
            html_snap, png_snap = _save_evidence(page, evidence_dir, f"page_changed_{order_no}")
            raise AssetPageChangedError(
                f"发版单 {order_no} 页面结构变化：未找到明细表 {self._selectors.entries_table}",
                missing_selector=self._selectors.entries_table,
                order_no=order_no,
                snapshot_file=html_snap,
                screenshot_file=png_snap,
            ) from exc

        ver_loc = page.locator(self._selectors.order_version)
        version_name = (ver_loc.first.inner_text() or "").strip() if ver_loc.count() > 0 else ""

        table_loc = page.locator(self._selectors.entries_table).first
        rows = table_loc.locator(self._selectors.entry_row)
        entries: list[RawOrderEntry] = []

        def _read_cell(row_loc: Any, sel: str) -> str:
            cell = row_loc.locator(sel)
            if cell.count() == 0:
                html_snap, png_snap = _save_evidence(page, evidence_dir, f"page_changed_{order_no}")
                raise AssetPageChangedError(
                    f"页面结构变化：未找到列选择器 {sel}",
                    missing_selector=sel,
                    order_no=order_no,
                    snapshot_file=html_snap,
                    screenshot_file=png_snap,
                )
            return (cell.first.inner_text() or "").strip()

        for idx in range(rows.count()):
            row = rows.nth(idx)
            module = _read_cell(row, self._selectors.col_module)
            repo = _read_cell(row, self._selectors.col_repo)
            branch = _read_cell(row, self._selectors.col_branch)
            commit = _read_cell(row, self._selectors.col_commit)
            manual_path = _read_cell(row, self._selectors.col_manual)
            sql_raw = _read_cell(row, self._selectors.col_sql)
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
