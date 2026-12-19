import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { OWNER_COOKIE, verifyOwnerSession } from "@/lib/owner-auth";
import { OwnerConsole } from "./owner-console";
import styles from "./owner.module.css";

export const dynamic = "force-dynamic";
export const metadata = { title: "Private owner console" };

export default async function OwnerPage() {
  const secret = process.env.JOBSIFT_OWNER_SESSION_SECRET?.trim() ?? "";
  const valid = /^[A-Za-z0-9_-]{43}$/.test(secret)
    && verifyOwnerSession((await cookies()).get(OWNER_COOKIE)?.value, Buffer.from(secret,"base64url"));
  if (!valid) redirect("/owner-login");
  return <main className={styles.console}><OwnerConsole /></main>;
}
