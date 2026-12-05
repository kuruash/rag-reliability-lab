export function ErrorState({ message }: { message: string }) {
  return <p className="state error-state" role="alert">{message}</p>;
}

export function LoadingState({ label = "Loading…" }: { label?: string }) {
  return <p className="state" aria-live="polite">{label}</p>;
}

export function EmptyState({ children }: { children: string }) {
  return <p className="state empty-state">{children}</p>;
}
