import { createFileRoute, Outlet } from "@tanstack/react-router";
import SettingsNav from "@/components/app/settings/SettingsNav";
import { useClinic } from "@/components/app/ClinicContext";

export const Route = createFileRoute("/_authed/settings")({
  component: SettingsLayout,
});

function SettingsLayout() {
  const { clinic } = useClinic();

  return (
    <div className="flex flex-col overflow-hidden rounded-2xl border border-black/5 bg-white shadow-lift lg:h-[calc(100vh-2rem)]">
      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        <SettingsNav clinicName={clinic?.name} />
        <div className="min-h-0 flex-1 overflow-y-auto p-3 sm:p-4">
          <Outlet />
        </div>
      </div>
    </div>
  );
}