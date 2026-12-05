import {
  Link2,
  CalendarClock,
  UserCog,
  BellRing,
  ListOrdered,
  Repeat2,
  Stethoscope,
  ClipboardList,
  Star,
  BarChart3,
  LayoutDashboard,
  Instagram,
  Sparkles,
} from "lucide-react";

const MAP = {
  Link2,
  CalendarClock,
  UserCog,
  BellRing,
  ListOrdered,
  Repeat2,
  Stethoscope,
  ClipboardList,
  Star,
  BarChart3,
  LayoutDashboard,
  Instagram,
};

export default function ModuleIcon({ name, className = "h-5 w-5" }) {
  const Icon = MAP[name] || Sparkles;
  return <Icon className={className} />;
}