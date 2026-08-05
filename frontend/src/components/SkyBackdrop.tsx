/**
 * Dark: true-void CRT · Light: static pixel soccer pitch.
 * Signature: lock reticle parked on the 99¢ band.
 */
export function SkyBackdrop({ theme }: { theme: "light" | "dark" }) {
  if (theme === "dark") {
    return <CrtVoidBackdrop />;
  }
  return <PixelPitchBackdrop />;
}

function CrtVoidBackdrop() {
  const line = "rgba(255,255,255,0.035)";
  const dot = "rgba(61,255,154,0.07)";
  const bloom =
    "radial-gradient(ellipse 50% 36% at 72% 14%, rgba(61,255,154,0.07), transparent 58%), radial-gradient(ellipse 36% 30% at 16% 78%, rgba(255,201,51,0.05), transparent 55%)";
  const sweep = "rgba(255,255,255,0.04)";

  return (
    <div
      className="pointer-events-none fixed inset-0 -z-10 overflow-hidden motion-safe:animate-flicker"
      aria-hidden
    >
      <div className="absolute inset-0" style={{ background: "#020304" }} />
      <div className="absolute inset-0" style={{ background: bloom }} />
      <div
        className="absolute inset-0"
        style={{
          backgroundImage: `radial-gradient(circle, ${dot} 1px, transparent 1.2px)`,
          backgroundSize: "14px 14px",
          opacity: 0.45,
        }}
      />
      <div
        className="absolute inset-0"
        style={{
          backgroundImage: `repeating-linear-gradient(
            0deg,
            transparent 0,
            transparent 2px,
            ${line} 2px,
            ${line} 3px
          )`,
        }}
      />
      <LockReticle night />
      <div
        className="absolute inset-0"
        style={{
          background:
            "radial-gradient(ellipse 90% 80% at 50% 45%, transparent 35%, rgba(0,0,0,0.88) 100%)",
        }}
      />
      <PriceTags night />
      <div
        className="absolute inset-x-0 top-0 h-20 motion-safe:animate-scan sm:h-28"
        style={{
          background: `linear-gradient(180deg, transparent, ${sweep}, transparent)`,
        }}
      />
    </div>
  );
}

function PixelPitchBackdrop() {
  const chalk = "rgba(236, 245, 232, 0.38)";
  const chalkSoft = "rgba(236, 245, 232, 0.22)";
  const stripeA = "#2f7a45";
  const stripeB = "#276b3c";
  const dirt = "#1e4d2c";

  return (
    <div
      className="pointer-events-none fixed inset-0 -z-10 overflow-hidden"
      aria-hidden
      style={{ contain: "strict" }}
    >
      <div
        className="absolute inset-0"
        style={{
          backgroundColor: dirt,
          backgroundImage: `repeating-linear-gradient(
            90deg,
            ${stripeA} 0,
            ${stripeA} 28px,
            ${stripeB} 28px,
            ${stripeB} 56px
          )`,
        }}
      />

      <div
        className="absolute inset-[5%] sm:inset-[6%]"
        style={{
          border: `3px solid ${chalk}`,
          boxShadow: `inset 0 0 0 1px ${chalkSoft}`,
        }}
      >
        <div
          className="absolute inset-x-0 top-1/2 -translate-y-1/2"
          style={{ borderTop: `3px solid ${chalk}` }}
        />
        <div
          className="absolute left-1/2 top-1/2 aspect-square w-[min(42vw,220px)] -translate-x-1/2 -translate-y-1/2"
          style={{ border: `3px solid ${chalk}`, borderRadius: "50%" }}
        />
        <div
          className="absolute left-1/2 top-1/2 h-2 w-2 -translate-x-1/2 -translate-y-1/2"
          style={{ background: chalk }}
        />
        <div
          className="absolute left-1/2 top-0 h-[18%] w-[46%] max-w-[22rem] -translate-x-1/2"
          style={{ border: `3px solid ${chalk}`, borderTop: "none" }}
        />
        <div
          className="absolute left-1/2 top-0 h-[8%] w-[22%] max-w-[10rem] -translate-x-1/2"
          style={{ border: `3px solid ${chalk}`, borderTop: "none" }}
        />
        <div
          className="absolute bottom-0 left-1/2 h-[18%] w-[46%] max-w-[22rem] -translate-x-1/2"
          style={{ border: `3px solid ${chalk}`, borderBottom: "none" }}
        />
        <div
          className="absolute bottom-0 left-1/2 h-[8%] w-[22%] max-w-[10rem] -translate-x-1/2"
          style={{ border: `3px solid ${chalk}`, borderBottom: "none" }}
        />

        <PitchSprites />
      </div>

      <div
        className="absolute inset-0 opacity-40"
        style={{
          backgroundImage:
            "radial-gradient(circle, rgba(20,36,28,0.14) 1px, transparent 1.2px)",
          backgroundSize: "12px 12px",
        }}
      />
      <div
        className="absolute inset-0"
        style={{
          backgroundImage: `repeating-linear-gradient(
            0deg,
            transparent 0,
            transparent 2px,
            rgba(20, 36, 28, 0.07) 2px,
            rgba(20, 36, 28, 0.07) 3px
          )`,
        }}
      />

      <LockReticle night={false} />
      <div
        className="absolute inset-0"
        style={{
          background:
            "radial-gradient(ellipse 78% 70% at 50% 42%, rgba(234,246,239,0.08) 0%, rgba(234,246,239,0.28) 48%, rgba(200,224,208,0.55) 100%)",
        }}
      />
      <PriceTags night={false} />
    </div>
  );
}

type Kit = {
  jersey: string;
  shorts: string;
  socks: string;
};

const HOME_KIT: Kit = {
  jersey: "#f2f5f0",
  shorts: "#14241c",
  socks: "#f2f5f0",
};

const AWAY_KIT: Kit = {
  jersey: "#b8860b",
  shorts: "#14241c",
  socks: "#b8860b",
};

const GK_KIT: Kit = {
  jersey: "#1a8f5a",
  shorts: "#14241c",
  socks: "#1a8f5a",
};

function PitchSprites() {
  return (
    <div className="absolute inset-0 overflow-hidden">
      <PixelPlayer kit={GK_KIT} className="absolute left-[12%] top-[10%] opacity-80" />
      <PixelPlayer kit={HOME_KIT} className="absolute left-[22%] top-[28%] opacity-85" />
      <PixelPlayer kit={HOME_KIT} className="absolute left-[38%] top-[36%] opacity-85" />
      <PixelPlayer kit={AWAY_KIT} className="absolute right-[24%] top-[52%] opacity-85" />
      <PixelPlayer kit={AWAY_KIT} className="absolute right-[18%] bottom-[22%] opacity-85" />
      <PixelPlayer kit={GK_KIT} className="absolute bottom-[6%] right-[12%] opacity-80" />

      <div className="absolute left-1/2 top-[3%] -translate-x-1/2">
        <PixelBall />
      </div>
    </div>
  );
}

function PixelPlayer({ kit, className }: { kit: Kit; className?: string }) {
  const skin = "#d8b090";
  const hair = "#2a2018";
  const boot = "#101410";
  return (
    <svg
      className={className}
      width={28}
      height={42}
      viewBox="0 0 14 21"
      shapeRendering="crispEdges"
      aria-hidden
      style={{ imageRendering: "pixelated" }}
    >
      <rect x="4" y="0" width="6" height="2" fill={hair} />
      <rect x="4" y="2" width="6" height="4" fill={skin} />
      <rect x="3" y="6" width="8" height="6" fill={kit.jersey} />
      <rect x="1" y="7" width="2" height="4" fill={skin} />
      <rect x="11" y="7" width="2" height="4" fill={skin} />
      <rect x="4" y="12" width="6" height="3" fill={kit.shorts} />
      <rect x="4" y="15" width="2" height="3" fill={kit.socks} />
      <rect x="8" y="15" width="2" height="3" fill={kit.socks} />
      <rect x="4" y="17" width="2" height="1" fill={skin} />
      <rect x="8" y="17" width="2" height="1" fill={skin} />
      <rect x="3" y="19" width="3" height="2" fill={boot} />
      <rect x="8" y="19" width="3" height="2" fill={boot} />
    </svg>
  );
}

function PixelBall() {
  return (
    <svg
      viewBox="0 0 8 8"
      width={16}
      height={16}
      shapeRendering="crispEdges"
      aria-hidden
      style={{ imageRendering: "pixelated" }}
    >
      <rect x="2" y="0" width="4" height="1" fill="#f4f7f2" />
      <rect x="1" y="1" width="6" height="1" fill="#f4f7f2" />
      <rect x="0" y="2" width="8" height="4" fill="#f4f7f2" />
      <rect x="1" y="6" width="6" height="1" fill="#f4f7f2" />
      <rect x="2" y="7" width="4" height="1" fill="#f4f7f2" />
      <rect x="3" y="1" width="2" height="2" fill="#14241c" />
      <rect x="1" y="3" width="2" height="2" fill="#14241c" />
      <rect x="5" y="3" width="2" height="2" fill="#14241c" />
      <rect x="3" y="5" width="2" height="2" fill="#14241c" />
    </svg>
  );
}

function LockReticle({ night }: { night: boolean }) {
  return (
    <div
      className="absolute left-1/2 top-[42%] hidden h-16 w-16 -translate-x-1/2 -translate-y-1/2 sm:block"
      style={{
        border: night
          ? "1px solid rgba(255,201,51,0.35)"
          : "2px solid rgba(184,134,11,0.45)",
        boxShadow: night
          ? "inset 0 0 0 1px rgba(61,255,154,0.12)"
          : "inset 0 0 0 1px rgba(26,143,90,0.2)",
      }}
    >
      <span
        className="absolute left-1/2 top-0 h-full w-px -translate-x-1/2"
        style={{
          background: night ? "rgba(255,201,51,0.45)" : "rgba(184,134,11,0.5)",
        }}
      />
      <span
        className="absolute left-0 top-1/2 h-px w-full -translate-y-1/2"
        style={{
          background: night ? "rgba(255,201,51,0.45)" : "rgba(184,134,11,0.5)",
        }}
      />
    </div>
  );
}

function PriceTags({ night }: { night: boolean }) {
  const edge = night ? "text-edge-dark/25" : "text-edge/35";
  const cold = night ? "text-cold-dark/40" : "text-cold/50";
  return (
    <>
      <span className={`absolute left-[4%] top-[18%] hidden font-display text-[8px] sm:inline ${edge}`}>
        98
      </span>
      <span className={`absolute right-[5%] top-[40%] hidden font-display text-[8px] sm:inline ${cold}`}>
        99
      </span>
      <span className={`absolute bottom-[22%] left-[8%] hidden font-display text-[8px] sm:inline ${edge}`}>
        $1
      </span>
    </>
  );
}
