/** Stable pseudo-random stars for night sky (no Math.random flicker). */
function seeded(i: number) {
  const x = Math.sin(i * 12.9898 + 78.233) * 43758.5453;
  return x - Math.floor(x);
}

const STARS = Array.from({ length: 88 }, (_, i) => ({
  id: i,
  left: `${seeded(i) * 100}%`,
  top: `${seeded(i + 40) * 88}%`,
  size: 1.2 + seeded(i + 90) * 2.8,
  delay: `${seeded(i + 11) * 3.2}s`,
  duration: `${2.2 + seeded(i + 7) * 2.8}s`,
  bright: seeded(i + 3) > 0.72,
}));

const CLOUDS = [
  { top: "18%", width: "42%", delay: "0s", opacity: 0.38 },
  { top: "36%", width: "28%", delay: "9s", opacity: 0.24 },
  { top: "26%", width: "36%", delay: "16s", opacity: 0.3 },
];

/**
 * Meteorological station sky — day sun + clouds, night moon + stars + aurora.
 * Lives at z-0 under the desk (z-10) so it never paints behind the body canvas.
 */
export function SkyBackdrop({ theme }: { theme: "light" | "dark" }) {
  return (
    <>
    <div
      className="pointer-events-none fixed inset-0 z-0 overflow-hidden"
      aria-hidden
    >
      {theme === "dark" ? (
        <>
          {/* Aurora washes — inline gradients so Tailwind arbitrary parsing can't drop them */}
          <div
            className="absolute -left-[20%] top-0 h-[60%] w-[75%] rounded-full motion-safe:animate-aurora"
            style={{
              background:
                "radial-gradient(ellipse at center, rgba(80,140,255,0.45) 0%, rgba(40,90,180,0.18) 42%, transparent 70%)",
            }}
          />
          <div
            className="absolute -right-[10%] top-[28%] h-[48%] w-[55%] rounded-full motion-safe:animate-aurora"
            style={{
              animationDelay: "4s",
              background:
                "radial-gradient(ellipse at center, rgba(120,70,220,0.28) 0%, rgba(50,80,160,0.14) 45%, transparent 72%)",
            }}
          />

          {/* Moon — soft glow; rgba stops avoid the dark ring hex→transparent creates */}
          <div className="absolute -right-10 -top-14 motion-safe:animate-float sm:-right-6 sm:-top-10 lg:right-0 lg:-top-2">
            <div
              className="h-56 w-56 sm:h-64 sm:w-64 lg:h-60 lg:w-60"
              style={{
                background:
                  "radial-gradient(circle, rgba(244,247,255,0.85) 0%, rgba(210,224,245,0.4) 32%, rgba(180,205,235,0.12) 52%, rgba(180,205,235,0) 72%)",
                filter: "blur(18px)",
              }}
            />
          </div>

          {STARS.map((star) => (
            <span
              key={star.id}
              className="absolute rounded-full motion-safe:animate-twinkle"
              style={{
                left: star.left,
                top: star.top,
                width: star.size,
                height: star.size,
                backgroundColor: "#eef4ff",
                animationDelay: star.delay,
                animationDuration: star.duration,
                boxShadow: star.bright
                  ? "0 0 8px 1px rgba(238,244,255,0.85)"
                  : "0 0 3px rgba(238,244,255,0.55)",
                opacity: star.bright ? 1 : 0.75,
              }}
            />
          ))}
        </>
      ) : (
        <>
          <div className="absolute -right-10 -top-14 motion-safe:animate-float sm:-right-6 sm:-top-10 lg:right-0 lg:-top-2">
            <div
              className="h-56 w-56 sm:h-64 sm:w-64 lg:h-60 lg:w-60"
              style={{
                background:
                  "radial-gradient(circle, rgba(255,247,214,0.9) 0%, rgba(255,210,122,0.45) 32%, rgba(255,200,100,0.12) 52%, rgba(255,200,100,0) 72%)",
                filter: "blur(18px)",
              }}
            />
          </div>
          {CLOUDS.map((cloud, i) => (
            <div
              key={i}
              className="absolute h-16 rounded-[100%] bg-white/55 blur-md motion-safe:animate-drift sm:h-20"
              style={{
                top: cloud.top,
                width: cloud.width,
                opacity: cloud.opacity,
                animationDelay: cloud.delay,
                animationDuration: `${26 + i * 6}s`,
              }}
            />
          ))}
        </>
      )}
    </div>
      {/* CRT glass sits above the sky but below the desk content (z-10). */}
      <div className="crt-glass" aria-hidden />
    </>
  );
}
