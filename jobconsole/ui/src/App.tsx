import { useEffect, useState } from "react";
import { api, token, whenSignedOut } from "./api";
import { RunList } from "./components/RunList";
import { RunView } from "./components/RunView";
import { SignIn } from "./components/SignIn";
import type { Me } from "./types";

function useHash() {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const on = () => setHash(window.location.hash);
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return hash;
}

export function App() {
  const [me, setMe] = useState<Me | null>(null);
  const [checked, setChecked] = useState(false);
  const hash = useHash();

  useEffect(() => {
    whenSignedOut(() => setMe(null));
    if (!token.get()) {
      setChecked(true);
      return;
    }
    api
      .me()
      .then(setMe)
      .catch(() => token.clear())
      .finally(() => setChecked(true));
  }, []);

  if (!checked) return null;
  if (!me) return <SignIn onSignedIn={setMe} />;

  const runId = /^#\/runs\/([0-9a-f-]{36})$/.exec(hash)?.[1];
  return (
    <>
      <nav className="top">
        <a href="#/">Job Console</a>
        <span className="who">
          {me.name} ({me.role}){" "}
          <button
            className="link"
            onClick={async () => {
              await api.signOut().catch(() => undefined);
              token.clear();
              setMe(null);
            }}
          >
            Sign out
          </button>
        </span>
      </nav>
      {runId ? <RunView key={runId} runId={runId} me={me} /> : <RunList />}
    </>
  );
}
