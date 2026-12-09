import { ApiError } from "../api/client";
import { AuthTokenError } from "./types";

export function authAwareErrorMessage(caught: unknown, fallback: string): string {
  if (caught instanceof AuthTokenError) return caught.message;
  if (caught instanceof ApiError && caught.status === 401) {
    return "Your session is no longer authorized. Please sign in again.";
  }
  if (caught instanceof ApiError && caught.status === 403) {
    return "Your account is not authorized for this RAG workspace.";
  }
  return caught instanceof Error ? caught.message : fallback;
}
