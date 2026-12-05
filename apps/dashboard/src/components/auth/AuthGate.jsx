import { redirect } from "@tanstack/react-router";
import { DefaultCatchBoundary } from "@/components/DefaultCatchBoundary";
import { authQuery } from "@/lib/auth";

// The login gate for the pathless layout route (src/routes/_authed.jsx),
// which gates every route under src/routes/_authed/ (their URLs carry no
// "_authed" segment):
//
//   createFileRoute("/_authed")({ beforeLoad: requireSignedIn, errorComponent: AuthGateError })
//
// beforeLoad reads the visitor from the router context (the QueryClient's
// cached `authQuery`, shared with useAuth()), so a child's loader never runs
// as an anonymous visitor. Signed out → /login with the way back. A /me
// outage (429, 503) is not a sign-out: it rejects here and reaches the error
// boundary, whose "Try again" asks the server again.
export async function requireSignedIn({ context, location }) {
  const { user } = await context.queryClient.ensureQueryData(authQuery);
  if (user) return { user };
  // Thrown rather than returned so the children's loaders never run without a user.
  throw redirect({ to: "/login", search: { returnTo: location.href } });
}

export function AuthGateError({ error }) {
  return <DefaultCatchBoundary error={error} />;
}
