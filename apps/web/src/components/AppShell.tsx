import type { ReactNode } from "react";

export type AppSection = "documents" | "search" | "chat";

interface AppShellProps {
  activeSection: AppSection;
  accountLabel: string | null;
  onSectionChange: (section: AppSection) => void;
  onSignOut: () => void;
  children: ReactNode;
}

const sections: Array<{ id: AppSection; label: string }> = [
  { id: "documents", label: "Documents" },
  { id: "search", label: "Search" },
  { id: "chat", label: "Chat" },
];

export function AppShell({ activeSection, accountLabel, onSectionChange, onSignOut, children }: AppShellProps) {
  return (
    <div className="app-shell">
      <header className="topbar">
        <div>
          <p className="eyebrow">RAG Reliability Lab</p>
          <h1>Document workspace</h1>
        </div>
        <div className="account-controls">
          {accountLabel && <span className="phase-badge">{accountLabel}</span>}
          <button onClick={onSignOut} type="button">Sign out</button>
        </div>
      </header>
      <div className="shell-body">
        <nav className="sidebar" aria-label="Primary navigation">
          {sections.map((section) => (
            <button
              className={activeSection === section.id ? "nav-item active" : "nav-item"}
              key={section.id}
              onClick={() => onSectionChange(section.id)}
              type="button"
            >
              {section.label}
            </button>
          ))}
        </nav>
        <main className="content">{children}</main>
      </div>
    </div>
  );
}
