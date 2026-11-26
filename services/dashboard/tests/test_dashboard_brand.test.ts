import { describe, expect, it } from "vitest";
import { normalizeDashboardLocale, resolveDashboardBrand } from "@/lib/dashboard-brand";
import { getDashboardCopy } from "@/lib/dashboard-copy";

describe("resolveDashboardBrand", () => {
  it("uses Japanese Kabosu defaults when no brand env is set", () => {
    expect(resolveDashboardBrand({})).toEqual({
      name: "録音カボス",
      shortName: "録音カボス",
      slug: "kabosu",
      locale: "ja",
      botName: "カボス",
      issueUrl: "https://github.com/FoundD-oka/generic_tldv/issues/new?template=bug_report.md",
      logoDark: undefined,
      logoLight: undefined,
    });
  });

  it("builds a Japanese Kabosu brand from runtime environment", () => {
    expect(
      resolveDashboardBrand({
        DASHBOARD_BRAND_NAME: "カボス",
        DASHBOARD_BRAND_SHORT_NAME: "カボス",
        DASHBOARD_BRAND_SLUG: "kabosu",
        DASHBOARD_LOCALE: "ja-JP",
        DEFAULT_BOT_NAME: "カボス",
      })
    ).toMatchObject({
      name: "カボス",
      shortName: "カボス",
      slug: "kabosu",
      locale: "ja",
      botName: "カボス",
      issueUrl: "https://github.com/FoundD-oka/generic_tldv/issues/new?template=bug_report.md",
    });
  });

  it("uses the repository issue form for Kabosu even when only the name is configured", () => {
    expect(
      resolveDashboardBrand({
        DASHBOARD_BRAND_NAME: "カボス",
        DASHBOARD_LOCALE: "ja-JP",
        DEFAULT_BOT_NAME: "カボス",
      })
    ).toMatchObject({
      slug: "kabosu",
      issueUrl: "https://github.com/FoundD-oka/generic_tldv/issues/new?template=bug_report.md",
    });
  });
});

describe("録音カボスへの改名", () => {
  it("keeps the kabosu slug and the bot name カボス when only the new product name is configured", () => {
    expect(
      resolveDashboardBrand({ DASHBOARD_BRAND_NAME: "録音カボス", DASHBOARD_LOCALE: "ja-JP" })
    ).toMatchObject({
      name: "録音カボス",
      shortName: "録音カボス",
      slug: "kabosu",
      botName: "カボス",
      issueUrl: "https://github.com/FoundD-oka/generic_tldv/issues/new?template=bug_report.md",
    });
  });
});

describe("normalizeDashboardLocale", () => {
  it("maps Japanese locales to ja and everything else to en", () => {
    expect(normalizeDashboardLocale("ja-JP")).toBe("ja");
    expect(normalizeDashboardLocale("en-US")).toBe("en");
    expect(normalizeDashboardLocale(undefined)).toBe("en");
  });
});

describe("Japanese dashboard navigation", () => {
  it("labels the meetings destination as 会議一覧", () => {
    expect(getDashboardCopy("ja").nav.meetings).toBe("会議一覧");
  });
});
