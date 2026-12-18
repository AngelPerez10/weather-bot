import { describe, expect, it } from "vitest";
import { cents, describeReason, dollars } from "./diagnostics";

describe("resultados del diagnóstico", () => {
  it("distingue PnL pendiente, cero y pérdida", () => {
    expect(dollars(null)).toBe("—");
    expect(dollars("0")).toContain("0.00");
    expect(dollars("-3.244171469145")).toContain("-$3.24");
    expect(dollars("-0.001")).toContain("−");
  });

  it("conserva fracciones de centavo y omite precios ausentes", () => {
    expect(cents("0.985")).toBe("98.5¢");
    expect(cents("0.999")).toBe("99.9¢");
    expect(cents(null)).toBe("—");
  });

  it("explica por separado los motivos de rechazo y de pérdida", () => {
    expect(describeReason("no_ask")).toBe("Sin oferta de venta");
    expect(describeReason("fees")).toBe("Coste de comisiones");
    expect(describeReason("custom_exit")).toBe("custom exit");
  });
});
