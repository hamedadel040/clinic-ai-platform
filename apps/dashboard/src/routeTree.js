// Hand-maintained route tree (plain JS). This replaces the generated
// src/routeTree.gen.ts, which was produced by the TanStack Start Vite plugin
// and is gone with the old platform. If a route file is added, renamed or moved,
// update this file by hand (same shape as the generated one: each route's
// `.update({ id, path, getParentRoute })`, children attached with
// `._addFileChildren(...)`).
//
// No /api/* routes: the WhatsApp webhook and jobs/run live on the backend.
// No /mfa route: the backend has no MFA.

import { Route as rootRouteImport } from "./routes/__root";
import { Route as IndexRouteImport } from "./routes/index";
import { Route as AuthedRouteImport } from "./routes/_authed";
import { Route as ForgotPasswordRouteImport } from "./routes/forgot-password";
import { Route as LoginRouteImport } from "./routes/login";
import { Route as RegisterRouteImport } from "./routes/register";
import { Route as ResetPasswordRouteImport } from "./routes/reset-password";
import { Route as AuthedAppointmentsRouteImport } from "./routes/_authed/appointments";
import { Route as AuthedDashboardRouteImport } from "./routes/_authed/dashboard";
import { Route as AuthedInboxRouteImport } from "./routes/_authed/inbox";
import { Route as AuthedHandoversRouteImport } from "./routes/_authed/handovers";
import { Route as AuthedReportsRouteImport } from "./routes/_authed/reports";
import { Route as AuthedSettingsRouteImport } from "./routes/_authed/settings";
import { Route as AuthedAssistantRouteImport } from "./routes/_authed/assistant";
import { Route as AuthedSimulatorRouteImport } from "./routes/_authed/simulator";
import { Route as AuthedTracesRouteImport } from "./routes/_authed/traces";
import { Route as AuthedSettingsIndexRouteImport } from "./routes/_authed/settings/index";
import { Route as AuthedSettingsAgentRouteImport } from "./routes/_authed/settings/agent";
import { Route as AuthedSettingsApiKeyRouteImport } from "./routes/_authed/settings/api-key";
import { Route as AuthedSettingsBookingRouteImport } from "./routes/_authed/settings/booking";
import { Route as AuthedSettingsTeamRouteImport } from "./routes/_authed/settings/team";
import { Route as AuthedSettingsWhatsappRouteImport } from "./routes/_authed/settings/whatsapp";

const IndexRoute = IndexRouteImport.update({
  id: "/",
  path: "/",
  getParentRoute: () => rootRouteImport,
});
const AuthedRoute = AuthedRouteImport.update({
  id: "/_authed",
  getParentRoute: () => rootRouteImport,
});
const ForgotPasswordRoute = ForgotPasswordRouteImport.update({
  id: "/forgot-password",
  path: "/forgot-password",
  getParentRoute: () => rootRouteImport,
});
const LoginRoute = LoginRouteImport.update({
  id: "/login",
  path: "/login",
  getParentRoute: () => rootRouteImport,
});
const RegisterRoute = RegisterRouteImport.update({
  id: "/register",
  path: "/register",
  getParentRoute: () => rootRouteImport,
});
const ResetPasswordRoute = ResetPasswordRouteImport.update({
  id: "/reset-password",
  path: "/reset-password",
  getParentRoute: () => rootRouteImport,
});
const AuthedAppointmentsRoute = AuthedAppointmentsRouteImport.update({
  id: "/appointments",
  path: "/appointments",
  getParentRoute: () => AuthedRoute,
});
const AuthedDashboardRoute = AuthedDashboardRouteImport.update({
  id: "/dashboard",
  path: "/dashboard",
  getParentRoute: () => AuthedRoute,
});
const AuthedInboxRoute = AuthedInboxRouteImport.update({
  id: "/inbox",
  path: "/inbox",
  getParentRoute: () => AuthedRoute,
});
const AuthedHandoversRoute = AuthedHandoversRouteImport.update({
  id: "/handovers",
  path: "/handovers",
  getParentRoute: () => AuthedRoute,
});
const AuthedReportsRoute = AuthedReportsRouteImport.update({
  id: "/reports",
  path: "/reports",
  getParentRoute: () => AuthedRoute,
});
const AuthedSettingsRoute = AuthedSettingsRouteImport.update({
  id: "/settings",
  path: "/settings",
  getParentRoute: () => AuthedRoute,
});
const AuthedAssistantRoute = AuthedAssistantRouteImport.update({
  id: "/assistant",
  path: "/assistant",
  getParentRoute: () => AuthedRoute,
});
const AuthedSimulatorRoute = AuthedSimulatorRouteImport.update({
  id: "/simulator",
  path: "/simulator",
  getParentRoute: () => AuthedRoute,
});
const AuthedTracesRoute = AuthedTracesRouteImport.update({
  id: "/traces",
  path: "/traces",
  getParentRoute: () => AuthedRoute,
});
const AuthedSettingsIndexRoute = AuthedSettingsIndexRouteImport.update({
  id: "/",
  path: "/",
  getParentRoute: () => AuthedSettingsRoute,
});
const AuthedSettingsAgentRoute = AuthedSettingsAgentRouteImport.update({
  id: "/agent",
  path: "/agent",
  getParentRoute: () => AuthedSettingsRoute,
});
const AuthedSettingsApiKeyRoute = AuthedSettingsApiKeyRouteImport.update({
  id: "/api-key",
  path: "/api-key",
  getParentRoute: () => AuthedSettingsRoute,
});
const AuthedSettingsBookingRoute = AuthedSettingsBookingRouteImport.update({
  id: "/booking",
  path: "/booking",
  getParentRoute: () => AuthedSettingsRoute,
});
const AuthedSettingsTeamRoute = AuthedSettingsTeamRouteImport.update({
  id: "/team",
  path: "/team",
  getParentRoute: () => AuthedSettingsRoute,
});
const AuthedSettingsWhatsappRoute = AuthedSettingsWhatsappRouteImport.update({
  id: "/whatsapp",
  path: "/whatsapp",
  getParentRoute: () => AuthedSettingsRoute,
});

const AuthedSettingsRouteChildren = {
  AuthedSettingsAgentRoute,
  AuthedSettingsApiKeyRoute,
  AuthedSettingsBookingRoute,
  AuthedSettingsTeamRoute,
  AuthedSettingsWhatsappRoute,
  AuthedSettingsIndexRoute,
};

const AuthedSettingsRouteWithChildren = AuthedSettingsRoute._addFileChildren(AuthedSettingsRouteChildren);

const AuthedRouteChildren = {
  AuthedAppointmentsRoute,
  AuthedDashboardRoute,
  AuthedInboxRoute,
  AuthedHandoversRoute,
  AuthedReportsRoute,
  AuthedSettingsRoute: AuthedSettingsRouteWithChildren,
  AuthedAssistantRoute,
  AuthedSimulatorRoute,
  AuthedTracesRoute,
};

const AuthedRouteWithChildren = AuthedRoute._addFileChildren(AuthedRouteChildren);

const rootRouteChildren = {
  IndexRoute,
  AuthedRoute: AuthedRouteWithChildren,
  ForgotPasswordRoute,
  LoginRoute,
  RegisterRoute,
  ResetPasswordRoute,
};

export const routeTree = rootRouteImport._addFileChildren(rootRouteChildren);
