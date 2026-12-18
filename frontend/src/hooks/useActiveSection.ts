import { useEffect, useState } from "react";

const SECTION_IDS = ["section-control", "section-markets", "section-diagnostics", "section-history"];

export function useActiveSection() {
  const [activeSection, setActiveSection] = useState("#section-control");

  useEffect(() => {
    const sections = SECTION_IDS.map((id) => document.getElementById(id))
      .filter((section): section is HTMLElement => section !== null);
    const visible = new Set<Element>();
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.add(entry.target);
        else visible.delete(entry.target);
      }
      // Pick the visible section nearest the reading line below the header.
      // Keep the last section selected in the gaps between panels.
      const current = sections.filter((section) => visible.has(section))
        .sort((a, b) => Math.abs(a.getBoundingClientRect().top - 88)
          - Math.abs(b.getBoundingClientRect().top - 88))[0];
      if (current) setActiveSection(`#${current.id}`);
    }, { rootMargin: "-88px 0px 0px 0px", threshold: [0, 0.25, 0.5, 0.75, 1] });

    sections.forEach((section) => observer.observe(section));
    return () => observer.disconnect();
  }, []);

  return activeSection;
}
