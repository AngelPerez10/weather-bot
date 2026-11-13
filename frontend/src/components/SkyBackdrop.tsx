const stars = [[6,30,0],[14,80,1],[27,44,2],[39,96,0],[52,28,1.5],[63,70,0],[71,40,3],[84,104,0],[93,56,.5]];

/** Decorative sky band in document flow. */
export function SkyBackdrop({ theme }: { theme: "light" | "dark" }) {
  return (
    <div className="sky" data-theme={theme} aria-hidden="true">
      <span className="sun" /><span className="moon" />
      <span className="cloud c1 motion-safe:animate-drift" />
      <span className="cloud c2 motion-safe:animate-drift" />
      <span className="cloud c3 motion-safe:animate-drift" />
      <div className="stars">
        {stars.map(([left, top, delay]) => (
          <span key={left} className="motion-safe:animate-twinkle"
            style={{ left: left + "%", top, animationDelay: delay + "s" }} />
        ))}
      </div>
    </div>
  );
}
