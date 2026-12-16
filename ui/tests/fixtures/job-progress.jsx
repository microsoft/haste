import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Button, FluentProvider, webLightTheme } from "@fluentui/react-components";
import { MemoryRouter } from "react-router-dom";
import OngoingJobs from "../../src/Components/Home/OngoingJobs";
import StatusIndicator from "../../src/Components/OtherComponents/StatusIndicator";
import "../../src/assets/css/style.css";
import "bootstrap/dist/css/bootstrap.min.css";

const cases = {
  Queued: { status: "Queued", currentStep: 0, totalSteps: 2, progressPct: 0, statusMessage: "" },
  "Running without metrics": { status: "InProgress", currentStep: 0, totalSteps: 2, progressPct: null, statusMessage: "" },
  "Running with metrics": {
    status: "InProgress", currentStep: 1, totalSteps: 4, progressPct: 25,
    statusMessage: "2026-01-01T00:00:00.000000+00:00: Training in progress",
  },
  "Percentage without counters": { status: "InProgress", progressPct: 25, statusMessage: "" },
  Processed: { status: "Processed", currentStep: 0, totalSteps: 2, progressPct: 0, statusMessage: "" },
  Failed: { status: "Failed", statusMessage: "" },
  Cancelled: { status: "Cancelled", statusMessage: "" },
  "Late cancellation": {
    status: "Cancelled",
    statusMessage: "2026-01-01T00:00:00.000000+00:00: Task already reached Processed before cancellation",
  },
  "Long message": {
    status: "InProgress", progressPct: 25,
    statusMessage: "2026-01-01T00:00:00.000000+00:00: A long training progress message that must remain available when the displayed text is truncated",
  },
  Legacy: { status: "InProgress" },
  Unknown: { statusMessage: "" },
};

export function Fixture() {
  const [value, setValue] = useState(cases.Queued);
  const [dashboard, setDashboard] = useState(false);
  return (
    <FluentProvider theme={webLightTheme}>
      <h1>Job progress fixture</h1>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        {Object.entries(cases).map(([name, props]) => (
          <Button key={name} onClick={() => setValue(props)}>{name}</Button>
        ))}
        <Button onClick={() => setValue(previous => ({ ...previous, statusMessage: "" }))}>
          Clear messages
        </Button>
        <Button onClick={() => setDashboard(true)}>Open dashboard</Button>
      </div>
      {dashboard && (
        <div data-testid="dashboard">
          <MemoryRouter><OngoingJobs /></MemoryRouter>
        </div>
      )}
      <div data-testid="status" style={{ padding: 24 }}>
        <StatusIndicator {...value} />
      </div>
    </FluentProvider>
  );
}

createRoot(document.getElementById("root")).render(<Fixture />);
