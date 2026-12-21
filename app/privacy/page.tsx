import type { Metadata } from "next";
import Link from "next/link";
import Navbar from "@/components/Navbar";

export const metadata: Metadata = {
  title: "Privacy & Data — MedAI Platform",
  description: "What MedAI stores, who can see it, which third parties are involved, and how long data is kept.",
};

const SECTIONS: { h: string; body: React.ReactNode }[] = [
  {
    h: "What this project is",
    body: (
      <>
        MedAI is a Final Year Project at Sindh Madressatul Islam University (SMIU). It is a screening aid for
        education and research. It is <strong>not a medical device</strong>, it is not registered with DRAP or any
        other regulator, and its results are <strong>not a diagnosis</strong>. Always confirm results with a
        qualified doctor.
      </>
    ),
  },
  {
    h: "What we store",
    body: (
      <ul>
        <li>Your account: name, email, age, gender and a securely hashed password.</li>
        <li>Each scan you analyze: a small thumbnail (256 px) of the image, the heatmap, the result and confidence, and the patient name, age and gender you enter for the report.</li>
        <li>AI Health Assistant: your chat messages, and short facts the assistant remembers about you (for example allergies). You can view and delete remembered facts on your profile.</li>
        <li>Medicine reminders you create, and a log of actions such as searches and emergency-number taps.</li>
      </ul>
    ),
  },
  {
    h: "Where it is stored and who can see it",
    body: (
      <>
        Data is stored in a Neon Postgres database and processed by our backend on Back4App. Only you and the
        project team (as admins) can view it. We do not sell or share it.
      </>
    ),
  },
  {
    h: "Third-party services",
    body: (
      <ul>
        <li><strong>Groq / Google Gemini</strong> — messages you type into the AI Health Assistant are sent to Groq&apos;s API (or Google&apos;s Gemini API if Groq is unavailable) to generate a reply. Do not include names, ID numbers or other identifying details in chat.</li>
        <li><strong>OpenStreetMap / Nominatim / OSRM</strong> — your search text and approximate location are sent to find nearby hospitals and directions.</li>
        <li><strong>Vercel, Back4App, Neon</strong> — hosting for the website, backend and database.</li>
      </ul>
    ),
  },
  {
    h: "How long we keep it",
    body: (
      <>
        Data is kept while the project is running and deleted after the final evaluation. You can
        delete any scan yourself from your profile (the bin icon on each scan), and delete chats from the
        assistant&apos;s chat history. To delete your whole account, use the Contact form on the home page
        and we will do so within 7 days.
      </>
    ),
  },
  {
    h: "Please do not upload",
    body: (
      <>
        Scans that show a patient&apos;s name, hospital number, CNIC or face. Crop these out first. Only upload
        images you have the right to share.
      </>
    ),
  },
];

export default function PrivacyPage() {
  return (
    <>
      <Navbar variant="app" />
      <main style={{ maxWidth: 760, margin: "0 auto", padding: "120px 24px 90px" }}>
        <span className="eyebrow">Privacy &amp; Data</span>
        <h1 style={{ fontSize: "clamp(30px, 4vw, 42px)", fontWeight: 700, margin: "10px 0 8px" }}>
          What we store and why
        </h1>
        <p style={{ color: "var(--muted)", fontSize: 14 }}>Last updated: December 2026</p>
        {SECTIONS.map((s) => (
          <section key={s.h} style={{ marginTop: 34 }}>
            <h2 style={{ fontSize: 21, fontWeight: 700, marginBottom: 10 }}>{s.h}</h2>
            <div className="privacy-body" style={{ color: "var(--body)", fontSize: 15, lineHeight: 1.75 }}>{s.body}</div>
          </section>
        ))}
        <p style={{ marginTop: 44 }}>
          <Link href="/" className="btn btn-secondary">Back to home</Link>
        </p>
      </main>
    </>
  );
}
