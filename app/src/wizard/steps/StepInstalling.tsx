import { useState, type ReactNode } from "react";
import { WButton, WizardShell } from "../components";
import { parseMigrationReport, type MigrationReport, type SkippedMemory } from "../../appConfig";

// ---------------------------------------------------------------------------
// Parser
// ---------------------------------------------------------------------------

// #898: the report is NOT the last line of the output — the wizard appends
// service/CLI trailer lines after the command's stdout. parseMigrationReport
// scans every line for the report JSON. The wizard also passes the report
// as its own field (Props.result.report), which wins when present.
function tryParseMigrationReport(stdout: string): MigrationReport | null {
  return parseMigrationReport(stdout);
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function formatBytes(n: number): string {
  if (n >= 1_048_576) return `${(n / 1_048_576).toFixed(1)} MB`;
  if (n >= 1_024) return `${(n / 1_024).toFixed(1)} KB`;
  return `${n} B`;
}

// ---------------------------------------------------------------------------
// MigrationSummaryCard
// ---------------------------------------------------------------------------

const preStyle: React.CSSProperties = {
  fontSize: 10.5,
  fontFamily: "DM Mono, Courier New, monospace",
  background: "rgba(0,0,0,0.25)",
  border: "1px solid var(--hairline)",
  color: "var(--text-mid)",
  padding: 10,
  borderRadius: 14,
  margin: 0,
  maxHeight: 220,
  overflowY: "auto",
  whiteSpace: "pre-wrap",
  lineHeight: 1.5,
};

function MigrationSummaryCard({ report }: { report: MigrationReport }) {
  const isCopy = report.source_kind === "companion-emergence";
  return isCopy ? (
    <CopySummary report={report} />
  ) : (
    <MigrateSummary report={report} />
  );
}

function CopySummary({ report }: { report: MigrationReport }) {
  return (
    <div
      style={{
        padding: "10px 12px",
        borderRadius: 16,
        background: "rgba(79,168,118,0.10)",
        border: "1px solid rgba(79,168,118,0.35)",
      }}
    >
      <div style={{ fontSize: 11, fontWeight: 500, color: "var(--text)", marginBottom: 6 }}>
        Transfer complete
      </div>
      <div style={{ fontSize: 10.5, color: "var(--text-mid)", lineHeight: 1.7 }}>
        <div>{formatBytes(report.bytes_copied)} copied across</div>
        {report.crystallizations_migrated > 0 && (
          <div>{report.crystallizations_migrated} crystallizations</div>
        )}
        <div style={{ marginTop: 6, fontStyle: "italic", color: "var(--text-mute)", fontSize: 10 }}>
          No migration needed — forward-copy.
        </div>
      </div>
    </div>
  );
}

function MigrateSummary({ report }: { report: MigrationReport }) {
  const [showSkipped, setShowSkipped] = useState(false);
  const skipped = report.memories_skipped;

  // Aggregate skip reasons
  const counts: Record<string, number> = {};
  for (const s of skipped) counts[s.reason] = (counts[s.reason] ?? 0) + 1;

  const visible = skipped.slice(0, 20);
  const overflow = skipped.length - visible.length;

  return (
    <div
      style={{
        padding: "10px 12px",
        borderRadius: 16,
        background: "rgba(79,168,118,0.10)",
        border: "1px solid rgba(79,168,118,0.35)",
      }}
    >
      <div style={{ fontSize: 11, fontWeight: 500, color: "var(--text)", marginBottom: 6 }}>
        Migration complete
      </div>
      <div style={{ fontSize: 10.5, color: "var(--text-mid)", lineHeight: 1.7 }}>
        <div>{report.memories_migrated} memories migrated</div>
        {report.crystallizations_migrated > 0 && (
          <div>{report.crystallizations_migrated} crystallizations migrated</div>
        )}
        {report.personality_copied && <div>Personality file copied</div>}
        {skipped.length > 0 && (
          <div style={{ marginTop: 8 }}>
            <div
              style={{
                fontSize: 10.5,
                color: "#a07434",
                textTransform: "uppercase",
                letterSpacing: "0.12em",
                marginBottom: 4,
                fontWeight: 600,
              }}
            >
              {skipped.length} skipped
            </div>
            {Object.entries(counts).map(([reason, count]) => (
              <div key={reason} style={{ paddingLeft: 8, fontSize: 10.5 }}>
                {reason}: {count}
              </div>
            ))}
            <button
              onClick={() => setShowSkipped((v) => !v)}
              style={{
                marginTop: 6,
                background: "none",
                border: "none",
                cursor: "pointer",
                fontSize: 10.5,
                color: "var(--accent)",
                padding: 0,
                fontFamily: "var(--font-ui)",
              }}
            >
              {showSkipped ? "Hide skipped IDs ▴" : "Show skipped IDs ▾"}
            </button>
            {showSkipped && (
              <div
                style={{
                  marginTop: 4,
                  paddingLeft: 8,
                  fontSize: 10.5,
                  fontFamily: "DM Mono, Courier New, monospace",
                  color: "var(--text-mid)",
                  lineHeight: 1.6,
                }}
              >
                {visible.map((s: SkippedMemory) => (
                  <div key={s.id}>
                    {s.id} — {s.reason}
                  </div>
                ))}
                {overflow > 0 && (
                  <div style={{ color: "var(--text-mute)" }}>+{overflow} more</div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

interface Props {
  step: number;
  totalSteps: number;
  result: { ok: boolean; output: string; error: string; report?: MigrationReport | null } | null;
  onRetry: () => void;
  /** #898: re-run the import with force — offered when the failure is an
   *  existing persona of the same name, so the import can be retried over
   *  it from this window. */
  onForceRetry?: () => void;
  /** #898: advance from a held summary (an import that skipped memories
   *  does not auto-advance). */
  onContinue?: () => void;
  onBack: () => void;
  avatar: ReactNode;
}

export function StepInstalling({ step, totalSteps, result, onRetry, onForceRetry, onContinue, onBack, avatar }: Props) {
  // #898: replacing an existing persona is destructive enough to confirm
  // in place before the force re-run starts.
  const [confirmReplace, setConfirmReplace] = useState(false);
  const report = result?.ok ? (result.report ?? tryParseMigrationReport(result.output)) : null;
  const heldForSkips = Boolean(report && report.memories_skipped.length > 0);
  const nameExistsFailure = Boolean(
    result && !result.ok && /already exists/i.test(`${result.output}\n${result.error}`),
  );
  return (
    <WizardShell
      step={step}
      totalSteps={totalSteps}
      title={result ? (result.ok ? "Installed" : "Install failed") : "Installing…"}
      subtitle={
        result
          ? result.ok
            ? heldForSkips
              ? "Your persona is ready — but the import left some memories out. Review them below, then Continue."
              : "Your persona is ready. Opening Companion Emergence…"
            : nameExistsFailure
              ? "A persona with this name already exists. You can go back and pick another name, or replace the existing one and import over it (a migrate backs the old persona up first)."
              : "The migrator returned a non-zero exit. Inspect the error and retry."
          : "Running uv run nell init — this may take a minute for migration runs."
      }
      avatar={avatar}
      footer={
        result && !result.ok ? (
          <>
            <WButton variant="ghost" onClick={onBack} small>
              ← Back
            </WButton>
            {nameExistsFailure && onForceRetry ? (
              confirmReplace ? (
                <WButton onClick={onForceRetry}>Confirm: replace it and import →</WButton>
              ) : (
                <WButton onClick={() => setConfirmReplace(true)}>Replace existing and import →</WButton>
              )
            ) : (
              <WButton onClick={onRetry}>Retry →</WButton>
            )}
          </>
        ) : result && result.ok && heldForSkips && onContinue ? (
          <WButton onClick={onContinue}>Continue →</WButton>
        ) : (
          <span
            style={{
              fontSize: 11.5,
              color: "var(--text-mute)",
              fontFamily: "var(--font-disp)",
              fontStyle: "italic",
            }}
          >
            {result?.ok ? "✓ done" : "working…"}
          </span>
        )
      }
    >
      {!result && <Spinner />}
      {result && (
        <div>
          {result.ok ? (
            report ? (
              <MigrationSummaryCard report={report} />
            ) : (
              <pre style={preStyle}>{result.output}</pre>
            )
          ) : (
            <pre style={preStyle}>{`${result.output}\n\n${result.error}`}</pre>
          )}
        </div>
      )}
    </WizardShell>
  );
}

function Spinner() {
  return (
    <div style={{ display: "flex", justifyContent: "center", padding: "30px 0" }}>
      <div
        style={{
          width: 15,
          height: 15,
          borderRadius: "50%",
          border: "2px solid rgba(255,255,255,0.15)",
          borderTopColor: "var(--accent)",
          animation: "spin 0.9s linear infinite",
        }}
      />
    </div>
  );
}
