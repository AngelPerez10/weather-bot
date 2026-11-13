import { describe, expect, it } from "vitest";
import { contractDegree } from "@/components/WeatherMarketsPanel";

describe("contractDegree", () => {
  it("reads a band without turning its hyphen into a minus sign", () => {
    expect(contractDegree("Will the highest temperature in Dallas be between 68-69°F on November 13?")).toBe("68–69°F");
  });

  it("keeps a genuine negative single degree", () => {
    expect(contractDegree("Will the lowest temperature in Moscow be -2°C on November 13?")).toBe("-2°C");
  });

  it("keeps a negative band", () => {
    expect(contractDegree("Will the lowest temperature in Toronto be between -3--2°C on November 13?")).toBe("-3–-2°C");
  });

  it("reads thresholds and plain degrees", () => {
    expect(contractDegree("Will the highest temperature in Chicago be 33°F or below on November 13?")).toBe("33°F");
    expect(contractDegree("Will the highest temperature in London be 12°C on November 13?")).toBe("12°C");
  });

  it("falls back to a dash without a degree", () => {
    expect(contractDegree("Will it rain?")).toBe("—");
  });
});
