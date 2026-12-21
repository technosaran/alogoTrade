import { Phase1EnginePanel } from "@/components/phase1-engine-panel";
import { SystemStatusPanel } from "@/components/system-status-panel";

export default function HomePage() {
  return (
    <div className="space-y-8">
      <SystemStatusPanel />
      <Phase1EnginePanel />
    </div>
  );
}
