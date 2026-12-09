import { useMemo, useState } from "react";
import { ApiClient } from "./api/client";
import { useAuthSession } from "./auth/AuthSessionContext";
import type { AuthSession } from "./auth/types";
import { AppShell, type AppSection } from "./components/AppShell";
import { ChatPage } from "./pages/ChatPage";
import { DocumentsPage } from "./pages/DocumentsPage";
import { SearchPage } from "./pages/SearchPage";

interface AppProps {
  apiClient?: ApiClient;
  authSession?: AuthSession;
}

export function App({ apiClient, authSession: injectedAuthSession }: AppProps) {
  const contextAuthSession = useAuthSession();
  const authSession = injectedAuthSession ?? contextAuthSession;
  const [section, setSection] = useState<AppSection>("documents");
  const resolvedApiClient = useMemo(
    () => apiClient ?? new ApiClient({
      baseUrl: import.meta.env.VITE_API_BASE_URL,
      accessTokenProvider: authSession?.getAccessToken,
    }),
    [apiClient, authSession?.getAccessToken],
  );

  if (!authSession) return <AuthRequiredState />;
  if (authSession.isLoading) return <LoadingState />;
  if (!authSession.isAuthenticated) return <AuthRequiredState error={authSession.error} onSignIn={authSession.signIn} />;
  if (authSession.error) return <AuthRequiredState error={authSession.error} onSignIn={authSession.signIn} />;

  return (
    <AppShell
      activeSection={section}
      accountLabel={authSession.userEmail}
      onSectionChange={setSection}
      onSignOut={authSession.signOut}
    >
      {section === "documents" && <DocumentsPage api={resolvedApiClient} />}
      {section === "search" && <SearchPage api={resolvedApiClient} />}
      {section === "chat" && <ChatPage api={resolvedApiClient} />}
    </AppShell>
  );
}

function LoadingState() {
  return <main className="content" aria-live="polite"><p className="state">Checking authentication…</p></main>;
}

function AuthRequiredState({ error, onSignIn }: { error?: Error | null; onSignIn?: () => Promise<void> }) {
  return (
    <main className="content">
      <div className="card">
        <h1>Sign in to RAG Reliability Lab</h1>
        {error && <p className="state error-state" role="alert">{error.message}</p>}
        {onSignIn && <button onClick={() => void onSignIn()} type="button">Sign in</button>}
      </div>
    </main>
  );
}
