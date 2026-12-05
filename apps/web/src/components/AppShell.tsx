import type { ReactNode } from "react";

export type AppSection = "documents" | "search" | "chat";

interface AppShellProps {
  activeSection: AppSection;
  onSectionChange: (section: AppSection) => void;
  children: ReactNode;
}

const sections: Array<{ id: AppSection; label: string }> = [
  { id: "documents", label: "Documents" },
  { id: "search", label: "Search" },
  { id: "chat", label: "Chat" },
];

export function AppShell({ activeSection, onSectionChange, children }: AppShellProps) {
  return (
    <div className="app-shell">
      <header className="topbar">
        <div>
          <p className="eyebrow">RAG Reliability Lab</p>
          <h1>Document workspace</h1>
        </div>
        <span className="phase-badge">Phase 6 foundation</span>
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
