import { useState, type ReactNode } from "react";
import { useDiagnostics } from "@/hooks/useDiagnostics";
import { cents, describeReason, dollars, type Amount, type PaperDiagnostics } from "@/lib/diagnostics";
import { contractDegree } from "./WeatherMarketsPanel";
import "./diagnostics.css";

const views = ["Oportunidades", "Esperas", "Ciudades", "Pérdidas"] as const;
type View = (typeof views)[number];

function time(value: string | null) {
  return value ? new Date(value).toLocaleTimeString("es-MX", { hour12: false }) : "—";
}

function Net({ value }: { value: Amount | null }) {
  const n = Number(value);
  return <strong className={n > 0 ? "text-win" : n < 0 ? "text-loss" : ""}>
    {n > 0 ? "+" : ""}{dollars(value)}
  </strong>;
}

function Measure({ title, value, detail }: { title: string; value: ReactNode; detail: string }) {
  return <div><dt>{title}</dt><dd>{value}</dd><dd>{detail}</dd></div>;
}

function ReportTable({ title, headings, children }: {
  title: string; headings: string[]; children: ReactNode;
}) {
  return <div className="diagnostic-scroll" role="region" aria-label={title} tabIndex={0}>
    <table>
      <caption className="sr-only">{title}</caption>
      <thead><tr>{headings.map((label) => <th key={label} scope="col">{label}</th>)}</tr></thead>
      <tbody>{children}</tbody>
    </table>
  </div>;
}

export function AviationWarning({ blocked = 0, retry = 0 }: {
  blocked?: number; retry?: number;
}) {
  const seconds = Math.max(blocked, retry);
  if (seconds <= 0) return null;
  const remaining = seconds >= 60 ? Math.ceil(seconds / 60) + " min" : seconds + " s";
  return <p className="diagnostic-warning" role="status">
    <strong>{blocked > 0 ? "AWC ha limitado las consultas (HTTP 429)." : "Se agotó la cuota local de AWC."}</strong>
    {" "}Se podrá volver a consultar en {remaining}. El bot sigue procesando los demás datos disponibles.
  </p>;
}

function BlockedEntries({ rows }: { rows: PaperDiagnostics["entry_blocks"] }) {
  if (!rows?.length) return null;
  return <>
    <div className="diagnostic-explainer">
      <h3>Por qué no se creó la orden</h3>
      <p>Último rechazo por resultado desde el arranque. Los importes incluyen la comisión prevista.</p>
    </div>
    <ReportTable title="Órdenes descartadas" headings={["Mercado", "Hora", "Disponible", "Mínimo", "Motivo"]}>
      {rows.map((row) => <tr key={row.market_id + row.outcome}>
        <th scope="row" title={row.title}>{row.city} · {contractDegree(row.title)} · {row.outcome === "Yes" ? "Sí" : "No"}</th>
        <td>{time(row.generated_at)}</td>
        <td>{dollars(row.budget)}</td>
        <td>{dollars(row.minimum)}</td>
        <td>{describeReason(row.reason)}</td>
      </tr>)}
    </ReportTable>
  </>;
}

function Opportunities({ data }: { data: PaperDiagnostics }) {
  const { races, discovery } = data;
  return <>
    <BlockedEntries rows={data.entry_blocks} />
    <div className="diagnostic-explainer">
      <h3>Precio en la primera lectura decisiva</h3>
      <p>Desde el arranque se descartaron {races.historical} cruces anteriores. De las {races.reports} lecturas nuevas,
        {" "}{races.fresh} tenían un libro vigente y {races.delayed} recibieron precio después.</p>
    </div>
    {races.recent.length ? <>
      <ReportTable title="Últimas lecturas" headings={["Estación", "Lado", "Recepción", "Oferta", "Volumen ≤ 98.5¢", "Estado"]}>
        {races.recent.map((row) => <tr key={row.market_id + row.side}>
          <th scope="row" title={row.question}>{row.station_id} · {contractDegree(row.question)}</th>
          <td>{row.side === "Yes" ? "Sí" : "No"}</td><td>{time(row.received_at)}</td>
          <td>{cents(row.best_ask)}</td>
          <td>{row["ask_shares_le_0.985"] ? Number(row["ask_shares_le_0.985"]).toFixed(2) : "—"}</td>
          <td>{row.purchased ? "Con compra" : describeReason(row.liquidity)}</td>
        </tr>)}
      </ReportTable>
      <p className="diagnostic-note">Entre las últimas {races.recent.length} lecturas hubo {races.visible_without_purchase} con volumen suficiente y sin compra registrada. El precio visible puede cambiar antes de ejecutar.</p>
    </> : <p className="diagnostic-empty">Aún no llegó una lectura nueva que defina un rango de temperatura.</p>}
    {Object.keys(races.reasons).length > 0 && <details className="diagnostic-note">
      <summary>Disponibilidad del precio al recibir cada informe</summary>
      <p>{Object.entries(races.reasons).map(([reason, count]) =>
        describeReason(reason) + " (" + count + ")").join(" · ")}</p>
    </details>}
    <p className="diagnostic-note">Gamma cada {discovery.recent_interval} s · Última consulta {time(discovery.last_scan)} · {discovery.notices} avisos de mercado · {discovery.recovered} fuentes recuperadas · {discovery.official_followups} consultas prioritarias al servicio meteorológico</p>
    <p className="diagnostic-note">Todas las fechas · {discovery.verified} enlaces verificados y {discovery.unverified} pendientes.
      {discovery.waiting_for_date > 0 && " De los pendientes, " + discovery.waiting_for_date + " siguen a la espera de que el proveedor admita la fecha solicitada."}
    </p>
    {Boolean(discovery.awc_http_429_count) && <p className="diagnostic-note">
      AWC rechazó {discovery.awc_http_429_count} solicitudes por exceso de consultas desde el arranque.
    </p>}
  </>;
}

function Delays({ study }: { study: PaperDiagnostics["study"] }) {
  if (!study.ready) return <p className="diagnostic-empty">Comparación de esperas inactiva.</p>;
  return <>
    <div className="diagnostic-explainer">
      <h3>Cuatro esperas ante la misma lectura</h3>
      <p>Pruebas independientes de hasta {dollars(study.notional)} por caso, con {study.latency_ms} ms de latencia.
        {" "}La cuenta principal conserva su espera de {study.main_wait_seconds} s para una fuente sin corroborar.</p>
    </div>
    <ReportTable title="Simulaciones por espera" headings={["Espera", "Casos", "Con oferta", "Compras", "Por resolver", "Ganadas / perdidas", "Neto"]}>
      {study.delays.map((row) => <tr key={row.seconds}>
        <th scope="row">{row.seconds} s</th><td>{row.samples}</td><td>{row.quoted}</td><td>{row.filled}</td>
        <td>{row.pending}</td><td>{row.wins} / {row.losses}</td><td><Net value={row.net} /></td>
      </tr>)}
    </ReportTable>
    {study.delays.some((row) => Object.keys(row.missed).length > 0) && (
      <details className="diagnostic-note">
        <summary>Motivos por los que no se simuló una compra</summary>
        {study.delays.map((row) => <p key={row.seconds}>{row.seconds} s · {Object.entries(row.missed)
          .map(([key, count]) => describeReason(key) + " (" + count + ")").join(" · ") || "Sin rechazos"}</p>)}
      </details>
    )}
    <p className="diagnostic-note">Últimos 30 días y casos pendientes. Se mantiene cada compra simulada hasta la resolución. El guion indica que aún no hay resultados definitivos.</p>
  </>;
}

function Cities({ results }: { results: PaperDiagnostics["performance"] }) {
  if (!results.cities.length) return <p className="diagnostic-empty">El ranking se formará con los primeros cierres.</p>;
  return <>
    <div className="diagnostic-explainer">
      <h3>Rentabilidad por ciudad</h3>
      <p>Ordenada por resultado neto de los últimos {results.closes} cierres. Cada venta parcial cuenta como un cierre. El retorno se calcula sobre el coste de las participaciones vendidas.</p>
    </div>
    <ReportTable title="Resultados por ciudad" headings={["Ciudad", "Cierres", "Ganados / perdidos", "Coste", "Comisiones", "Retorno", "Neto"]}>
      {results.cities.map((row) => <tr key={row.city}>
        <th scope="row">{row.city}</th><td>{row.closes}</td><td>{row.wins} / {row.losses}</td>
        <td>{dollars(row.cost)}</td><td>{dollars(row.fees)}</td>
        <td>{row.return_percent === null ? "—" : Number(row.return_percent).toFixed(2) + "%"}</td>
        <td><Net value={row.net} /></td>
      </tr>)}
    </ReportTable>
  </>;
}

function Losses({ results }: { results: PaperDiagnostics["performance"] }) {
  return <>
    <div className="diagnostic-explainer">
      <h3>Qué ocurrió en los cierres negativos</h3>
      <p>Ganancia media {dollars(results.average_win)} · Pérdida media {dollars(results.average_loss)} · Mayor caída acumulada {dollars(results.max_drawdown)}</p>
      {results.profit_factor !== null && <p>
        Por cada dólar perdido, los cierres positivos aportaron {dollars(results.profit_factor)}.
      </p>}
    </div>
    {results.losses.length ? <>
      <ReportTable title="Últimos cierres negativos" headings={["Ciudad", "Fecha", "Lado", "Entrada / salida", "Motivo registrado", "Ganancias medias", "Neto"]}>
        {results.losses.map((row) => <tr key={row.trade_id}>
          <th scope="row">{row.city} {row.station && <small>· {row.station}</small>}</th>
          <td>{new Date(row.closed_at).toLocaleDateString("es-MX")}</td>
          <td>{row.side === "Yes" ? "Sí" : "No"}</td><td>{cents(row.entry)} / {cents(row.exit)}</td>
          <td title={row.reason}>{describeReason(row.category)}</td>
          <td>{row.average_wins_to_recover ?? "—"}</td><td><Net value={row.net} /></td>
        </tr>)}
      </ReportTable>
      <p className="diagnostic-note">La columna de ganancias medias expresa el tamaño de cada pérdida en cierres positivos promedio, redondeado hacia arriba. Se muestran hasta 50 pérdidas.</p>
    </> : <p className="diagnostic-empty">No hay cierres negativos en la muestra.</p>}
  </>;
}

export function DiagnosticsPanel({ refreshing }: { refreshing: boolean }) {
  const { data, offline } = useDiagnostics(refreshing);
  const [view, setView] = useState<View>("Oportunidades");
  return <DiagnosticsView data={data} offline={offline} view={view} onViewChange={setView} />;
}

interface DiagnosticsViewProps {
  data: PaperDiagnostics | null;
  offline: boolean;
  view: View;
  onViewChange: (view: View) => void;
}

export function DiagnosticsView({ data, offline, view, onViewChange }: DiagnosticsViewProps) {
  const risk = data?.risk;
  const problems = data?.discovery.errors.filter((key) => key !== "awc_rate_limited") ?? [];
  return <section id="section-diagnostics" className="boleto-anchor boleto-panel diagnostics" aria-labelledby="analysis-heading">
    <div className="boleto-panel-heading flex flex-wrap items-center justify-between gap-2">
      <h2 id="analysis-heading" className="font-display text-3xl font-bold uppercase">Análisis del bot</h2>
      <span className="text-sm text-muted">Simulación en USD · {data ? time(data.as_of) : "Esperando datos"}</span>
    </div>
    {offline && <p role="status" className="diagnostic-warning">Sin conexión al diagnóstico. {data && "Se conserva la última lectura."}</p>}
    {data && risk && <>
      <AviationWarning blocked={data.discovery.awc_blocked_seconds} retry={data.discovery.awc_retry_seconds} />
      {(problems.length > 0 || data.study.error) && <p role="status" className="diagnostic-warning">
        Datos incompletos en {[...problems.map(describeReason), ...(data.study.error ? ["comparación de esperas"] : [])].join(", ")}.
      </p>}
      <dl className="diagnostic-measures">
        <Measure title="Neto de cierres" value={data.performance.closes ? <Net value={data.performance.net} /> : "—"}
          detail={data.performance.closes + " cierres · " + dollars(data.performance.fees) + " en comisiones"} />
        <Measure title="Riesgo disponible hoy" value={risk.enabled ? dollars(risk.remaining) : "Sin límite conjunto"}
          detail={dollars(risk.daily_limit) + " al día" + (risk.enabled && risk.per_order_limit != null
            ? " · Hasta " + dollars(risk.per_order_limit) + " por compra" : "")} />
        <Measure title="Enlaces de hoy" value={data.discovery.active_urls
          ? data.discovery.active_verified + " / " + data.discovery.active_urls : "—"}
          detail="Verificados según la fecha local de cada estación" />
        <Measure title="Mercados nuevos" value={data.discovery.early_additions}
          detail={data.discovery.scans + " consultas rápidas desde el inicio"} />
      </dl>
      {risk.enabled && <details className="diagnostic-note diagnostic-risk">
        <summary>Cómo se calcula el riesgo disponible</summary>
        <p>Resultado de hoy <Net value={risk.realized_today} /> · Posiciones abiertas {dollars(risk.open_cost)} · Compras reservadas {dollars(risk.reserved_buys)}</p>
        <p>El límite diario descuenta las pérdidas netas, el coste abierto y las compras reservadas con comisiones. Las ganancias del día no aumentan el límite. El día cambia a medianoche en Ciudad de México.</p>
        {risk.minimum_notional != null && <p>El mínimo habitual por orden es {dollars(risk.minimum_notional)}. Siempre se respeta el lote mínimo de cada mercado.</p>}
        {Object.entries(data.discovery.book_minimum_lots ?? {}).map(([size, count]) =>
          <p key={size}>{count} libros con un lote mínimo de {size} acciones.</p>)}
      </details>}
      <div className="diagnostic-nav" role="group" aria-label="Vistas del análisis">
        {views.map((label) => <button type="button" key={label} aria-pressed={view === label}
          onClick={() => onViewChange(label)}>{label}</button>)}
      </div>
      {view === "Oportunidades" && <Opportunities data={data} />}
      {view === "Esperas" && <Delays study={data.study} />}
      {view === "Ciudades" && <Cities results={data.performance} />}
      {view === "Pérdidas" && <Losses results={data.performance} />}
    </>}
  </section>;
}
