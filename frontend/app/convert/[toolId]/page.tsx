import type { Metadata } from "next";

import { Converter } from "@/components/converter";
import { PdfEditor } from "@/components/pdf-editor";
import { PdfPageManager } from "@/components/pdf-page-manager";
import { getToolForMetadata } from "@/lib/tool-catalog";

interface PageProps {
  params: Promise<{ toolId: string }>;
}

// These entry points share the visual page organizer. The old tools remain
// available through the API, but the browser sends them to the same workspace
// so deleting, reordering, and rotating pages always happens on thumbnails
// instead of a blind comma-separated page list.
const PAGE_MANAGER_TOOLS = new Set([
  "organize-pdf",
  "remove-pages",
  "reorder-pdf",
  "rotate-pdf",
]);

function fallbackLabel(toolId: string): string {
  return toolId
    .split("-")
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

export async function generateMetadata({ params }: PageProps): Promise<Metadata> {
  const { toolId } = await params;
  // Prefer the registry's Indonesian label and description. Without this the
  // page inherited the global "Konversi PDF..." description, which is wrong
  // for tools such as merge/split/rotate, and the title was a slugified
  // English-looking name ("Merge Pdf").
  const tool = await getToolForMetadata(toolId);
  if (tool) {
    return { title: tool.label, description: tool.description };
  }
  return { title: fallbackLabel(toolId) };
}

export default async function ConvertToolPage({ params }: PageProps) {
  const { toolId } = await params;
  // Editing posts a structured element list instead of a plain option form, so
  // it has its own workspace rather than the generic converter UI.
  if (toolId === "edit-pdf") return <PdfEditor />;
  if (PAGE_MANAGER_TOOLS.has(toolId)) return <PdfPageManager toolId={toolId} />;
  return <Converter toolId={toolId} />;
}
