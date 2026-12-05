import { createFileRoute, Outlet } from "@tanstack/react-router";
import SettingsNav from "@/components/app/settings/SettingsNav";
import { useClinic } from "@/components/app/ClinicContext";

export const Route = createFileRoute("/_authed/settings")({
  component: SettingsLayout,
});

// Full-screen settings: a fixed overlay over the whole app with its OWN
// sidebar on the LEFT side of the screen (physical left — the outer
// container is dir="ltr" so the first flex child lands on the left, while
// all text inside stays RTL). A back button at the top of the sidebar
// returns to the dashboard. The AppShell underneath stays mounted but
// is covered by the overlay.
function SettingsLayout() {
  const { clinic } = useClinic();

  return (
    <div dir="ltr" className="fixed inset-0 z-50 flex flex-col bg-background lg:flex-row">
      <aside
        dir="rtl"
        className="flex w-full shrink-0 flex-col border-b border-black/5 bg-white lg:h-full lg:w-64 lg:overflow-y-auto lg:border-b-0 lg:border-r"
      >
        <SettingsNav clinicName={clinic?.name} />
      </aside>
      <div dir="rtl" className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto w-full max-w-4xl px-4 py-5 sm:px-6 lg:px-8 lg:py-8">
          <Outlet />
        </div>
      </div>
    </div>
  );
}
