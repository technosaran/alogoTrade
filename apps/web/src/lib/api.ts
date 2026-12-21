export interface ApiMeta {
  request_id: string;
  timestamp: string;
  version: string;
}

export interface ApiError {
  code: string;
  message: string;
}

export interface ApiResponse<T> {
  success: boolean;
  data: T | null;
  error: ApiError | null;
  meta: ApiMeta;
}

export interface HealthReport {
  status: "healthy";
  service: string;
  environment: string;
  trading_mode: string;
  live_trading_enabled: boolean;
}

export interface DependencyStatus {
  status: "healthy" | "unavailable" | "unconfigured";
  detail: string;
}

export interface ReadinessReport {
  status: "ready" | "not_ready";
  dependencies: Record<string, DependencyStatus>;
}

export interface BackendCheckResult<T> {
  ok: boolean;
  httpStatus: number | null;
  payload: ApiResponse<T> | null;
  networkError: string | null;
}

export function getApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  return (configured && configured.length > 0 ? configured : "http://127.0.0.1:8000").replace(
    /\/+$/,
    "",
  );
}

async function fetchEndpoint<T>(path: string): Promise<BackendCheckResult<T>> {
  const url = `${getApiBaseUrl()}${path}`;
  try {
    const response = await fetch(url, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
    });

    const contentType = response.headers.get("content-type") ?? "";
    if (!contentType.includes("application/json")) {
      return {
        ok: false,
        httpStatus: response.status,
        payload: null,
        networkError: `Unexpected non-JSON response (HTTP ${response.status}).`,
      };
    }

    const payload = (await response.json()) as ApiResponse<T>;
    return {
      ok: response.ok && payload.success,
      httpStatus: response.status,
      payload,
      networkError: null,
    };
  } catch (err) {
    const message =
      err instanceof Error ? err.message : "Unable to reach backend API.";
    return {
      ok: false,
      httpStatus: null,
      payload: null,
      networkError: message,
    };
  }
}

export function fetchSystemHealth(): Promise<BackendCheckResult<HealthReport>> {
  return fetchEndpoint<HealthReport>("/api/v1/health");
}

export function fetchSystemReadiness(): Promise<BackendCheckResult<ReadinessReport>> {
  return fetchEndpoint<ReadinessReport>("/api/v1/ready");
}
