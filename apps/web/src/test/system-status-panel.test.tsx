import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SystemStatusPanel } from "@/components/system-status-panel";

describe("SystemStatusPanel", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders Phase 0 honest empty states without fake market data", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("Connection refused"));

    render(<SystemStatusPanel />);

    expect(screen.getByText("System Foundation Status")).toBeInTheDocument();
    expect(
      screen.getByText("Phase 1+ Subsystems (Honest Empty State)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Market Data Ingestion")).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText("Unreachable")).toBeInTheDocument();
    });
  });

  it("displays healthy backend and ready PostgreSQL status from API endpoints", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/health")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              status: "healthy",
              service: "personal-quant-trading-system",
              environment: "development",
              trading_mode: "disabled",
              live_trading_enabled: false,
            },
            error: null,
            meta: {
              request_id: "req-1",
              timestamp: "2026-12-21T16:00:00Z",
              version: "0.1.0",
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }

      return new Response(
        JSON.stringify({
          success: true,
          data: {
            status: "ready",
            dependencies: {
              database: {
                status: "healthy",
                detail: "PostgreSQL connection verified.",
              },
            },
          },
          error: null,
          meta: {
            request_id: "req-2",
            timestamp: "2026-12-21T16:00:00Z",
            version: "0.1.0",
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<SystemStatusPanel />);

    await waitFor(() => {
      expect(screen.getByText("Healthy")).toBeInTheDocument();
      expect(screen.getByText("ready")).toBeInTheDocument();
      expect(screen.getByText("PostgreSQL connection verified.")).toBeInTheDocument();
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
