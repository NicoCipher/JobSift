"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useRef } from "react";
import { liveMode, operatorMode } from "@/lib/api/client";
import { UiIcon, type IconName } from "@/components/ui-icon";
import type { Client, Session } from "@/lib/contracts/service";

const navigation = [
  ["Dashboard", "/dashboard"],
  ["Clients", "/clients"],
  ["Review", "/review"],
  ["Operations", "/operations"],
  ["Jobs", "/jobs"],
  ["Search Briefs", "/briefs"],
  ["Runs", "/runs"],
  ["History", "/history"],
  ["Diagnostics", "/diagnostics"],
  ["Settings", "/settings"],
];

// Three unmistakable primary destinations for the operator experience.
const operatorNavigation = [
  ["Home", "/dashboard"],
  ["Search", "/operations"],
  ["Review", "/review"],
  ["Sheets", "/clients"],
];

const navIcons: Record<string, IconName> = {
  "/dashboard": "home",
  "/operations": "radar",
  "/clients": "database",
  "/review": "review",
  "/jobs": "briefcase",
  "/briefs": "review",
  "/runs": "activity",
  "/history": "clock",
  "/diagnostics": "activity",
  "/settings": "settings",
};

const localServiceNavigation = navigation.filter(([, path]) =>
  ["/clients", "/review", "/operations", "/jobs", "/settings"].includes(path),
);

export function Shell({
  children,
  client,
  session,
}: {
  children: React.ReactNode;
  client: Client | null;
  session: Session | null;
}) {
  const pathname = usePathname();
  const dialog = useRef<HTMLDialogElement>(null);
  const menu = useRef<HTMLButtonElement>(null);

  const close = () => {
    dialog.current?.close();
    menu.current?.focus();
  };

  const isCurrent = (path: string) => {
    if (path === "/clients") {
      return pathname === "/clients" || pathname.startsWith("/clients/");
    }
    return pathname === path;
  };

  const links = (mobile = false) => {
    const items = operatorMode
      ? operatorNavigation
      : liveMode
        ? localServiceNavigation
        : navigation;
    return (
      <nav
        className={mobile ? "menu-navigation" : "workspace-navigation"}
        aria-label={mobile ? "Mobile primary navigation" : "Primary navigation"}
      >
        {items.map(([name, path]) => (
          <Link
            key={path}
            href={path}
            aria-current={isCurrent(path) ? "page" : undefined}
            onClick={mobile ? close : undefined}
          >
            <UiIcon name={navIcons[path] ?? "layers"} size={19} />
            <span>{name}</span>
          </Link>
        ))}
      </nav>
    );
  };

  const clientScope = operatorMode
    ? "Private"
    : `Client: ${client?.display_name ?? "Unavailable"}`;
  const operatorLabel = operatorMode
    ? "Owner only"
    : `${session?.display_name ?? "Operator"} · ${liveMode ? "trusted local session" : "fixture session"}`;
  const activeOperatorSection =
    pathname === "/dashboard" ? "Home" :
    pathname === "/review"
      ? "Review"
      : pathname === "/clients" || pathname.startsWith("/clients/")
        ? "Sheets"
        : pathname === "/settings"
          ? "Settings"
          : "Search";

  return (
    <>
      <a className="skip" href="#main">
        Skip to main content
      </a>
      <header className="topbar">
        {!operatorMode ? (
          <button
            ref={menu}
            className="menu-button"
            onClick={() => dialog.current?.showModal()}
            aria-haspopup="dialog"
            aria-label="Menu"
          >
            <UiIcon name="menu" />
          </button>
        ) : null}
        <div className="js-brand-group">
          <Link href={operatorMode ? "/dashboard" : liveMode ? "/clients" : "/jobs"} className="wordmark">
            <span className="brand-symbol"><UiIcon name="layers" size={18} /></span>
            <span className="brand-name">Job<span>Sift</span></span>
          </Link>
          {operatorMode && pathname !== "/owner-login" ? (
            <span className="js-topbar-crumb" aria-hidden="true">
              <span className="js-topbar-slash">/</span>
              <span className="js-topbar-section">{activeOperatorSection}</span>
            </span>
          ) : null}
        </div>
        {operatorMode ? (
          <div className="topbar-actions">
            <Link
              href="/settings"
              className="topbar-settings-link"
              aria-label="Settings"
              aria-current={pathname === "/settings" ? "page" : undefined}
            >
              <UiIcon name="settings" size={18} />
            </Link>
          </div>
        ) : (
          <>
            <span className="client-scope">{clientScope}</span>
            <span className="operator">{operatorLabel}</span>
          </>
        )}
      </header>
      <div className="shell">
        <aside className="sidebar">
          <p className="sidebar-heading">WORKSPACE</p>
          {links()}
          {operatorMode ? (
            <nav className="workspace-utility-navigation" aria-label="Workspace settings">
              <Link
                href="/clients/new"
                aria-current={pathname === "/clients/new" ? "page" : undefined}
              >
                <UiIcon name="plus" size={17} />
                <span>Add Sheet</span>
              </Link>
              <Link
                href="/settings"
                aria-current={pathname === "/settings" ? "page" : undefined}
              >
                <UiIcon name="settings" size={17} />
                <span>Settings</span>
              </Link>
            </nav>
          ) : null}
          <div className="sidebar-foot">
            <strong><UiIcon name="shield" size={16} /> Private workspace</strong>
            <p>Verified employer links. Your delivery rules stay in control.</p>
          </div>
        </aside>
        <main id="main" tabIndex={-1}>
          <div className={operatorMode ? "sr-only" : "evidence-label"}>
            <span className="fixture-tag">
              {operatorMode
                ? "Production"
                : liveMode
                  ? "Local service"
                  : "Development fixtures"}
            </span>
            <span>
              {operatorMode
                ? "Live operator controls · backend remains authoritative"
                : liveMode
                  ? "Registered local-service evidence"
                  : "Development fixtures · production commands stay server-side"}
            </span>
          </div>
          {children}
        </main>
      </div>
      {operatorMode && pathname !== "/owner-login" ? (
        <nav className="mobile-dock" aria-label="Mobile primary navigation">
          {operatorNavigation.map(([name, path]) => (
            <Link key={path} href={path} aria-current={isCurrent(path) ? "page" : undefined}>
              <UiIcon name={navIcons[path] ?? "radar"} size={18} />
              <span>{name}</span>
            </Link>
          ))}
        </nav>
      ) : null}
      <dialog
        ref={dialog}
        className="mobile-menu"
        aria-label="Navigation"
        onClose={() => menu.current?.focus()}
      >
        <div className="dialog-head">
          <strong>JobSift</strong>
          <button onClick={close}><UiIcon name="close" /> Close menu</button>
        </div>
        <p className="secondary">
          {operatorMode
            ? "Production operator workspace"
            : `${client?.display_name ?? "Unavailable"} · ${liveMode ? "local service" : "fixture"}`}
        </p>
        {links(true)}
      </dialog>
    </>
  );
}
