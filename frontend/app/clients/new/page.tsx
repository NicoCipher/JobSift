import { ClientOnboardingWizard } from "@/components/client-onboarding-wizard";
import Link from "next/link";
import { UiIcon } from "@/components/ui-icon";

export const metadata = { title: "Add client" };

export default function NewClientPage() {
  return (
    <div className="section-content">
      <header className="page-head"><p className="page-eyebrow">Sheet setup</p><h1>Add a sheet</h1><p className="scope-line">Choose what JobSift should find and which authorized Google Sheet receives verified links.</p><Link href="/clients" className="operator-text-link"><UiIcon name="arrow-left" size={16}/> Back to sheets</Link></header>
      <ClientOnboardingWizard />
    </div>
  );
}
