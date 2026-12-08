import { useState } from 'react';
import ClaimsView from './views/ClaimsView';
import ReconciliationView from './views/ReconciliationView';
import './App.css';

const TABS = [
  { id: 'claims', label: 'Claims intake & queue' },
  { id: 'recon', label: 'Reconciliation report' },
];

export default function App() {
  const [tab, setTab] = useState('claims');

  return (
    <div className="app">
      <header className="topbar">
        <div className="topbar__brand">
          <span className="topbar__logo">₹</span>
          <div>
            <h1>Claims Triage &amp; Settlement Reconciliation</h1>
            <p className="muted">
              deterministic rules + SQL own the money math · AI only summarizes
            </p>
          </div>
        </div>
        <nav className="tabs">
          {TABS.map((t) => (
            <button
              key={t.id}
              className={`tab ${tab === t.id ? 'tab--on' : ''}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
      </header>

      <main>
        {tab === 'claims' ? <ClaimsView /> : <ReconciliationView />}
      </main>

      <footer className="footer muted">
        Money is NUMERIC(18,2) / Decimal end-to-end — amounts render as strings,
        never floats.
      </footer>
    </div>
  );
}
