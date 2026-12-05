import { useState } from "react";
import { ApiClient } from "./api/client";
import { AppShell, type AppSection } from "./components/AppShell";
import { ChatPage } from "./pages/ChatPage";
import { DocumentsPage } from "./pages/DocumentsPage";
import { SearchPage } from "./pages/SearchPage";

interface AppProps {
  apiClient?: ApiClient;
}

export function App({ apiClient = new ApiClient({ baseUrl: import.meta.env.VITE_API_BASE_URL }) }: AppProps) {
  const [section, setSection] = useState<AppSection>("documents");
  return <AppShell activeSection={section} onSectionChange={setSection}>{section === "documents" && <DocumentsPage api={apiClient} />}{section === "search" && <SearchPage api={apiClient} />}{section === "chat" && <ChatPage api={apiClient} />}</AppShell>;
}
