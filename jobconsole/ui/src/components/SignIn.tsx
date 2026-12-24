import { useState } from "react";
import { api, token } from "../api";
import type { Me } from "../types";

export function SignIn({ onSignedIn }: { onSignedIn: (me: Me) => void }) {
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  return (
    <main className="sign-in">
      <h1>Job Console</h1>
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setError(null);
          try {
            const r = await api.signIn(name, password);
            token.set(r.token);
            setPassword("");
            onSignedIn(r.user);
          } catch {
            setError("Wrong name or password.");
          }
        }}
      >
        <label>
          Name
          <input autoComplete="username" value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label>
          Password
          <input
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        <button type="submit">Sign in</button>
        {error && <p role="alert">{error}</p>}
      </form>
    </main>
  );
}
