import { createContext, useContext } from "react";
import type { AuthSession } from "./types";

export const AuthSessionContext = createContext<AuthSession | null>(null);

export function useAuthSession(): AuthSession | null {
  return useContext(AuthSessionContext);
}
