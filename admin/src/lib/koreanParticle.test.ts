import { describe, expect, it } from "vitest";
import { statusChangeLabel, withRo } from "./koreanParticle";

describe("withRo", () => {
  it("uses 으로 after batchim", () => {
    expect(withRo("준비 중")).toBe("준비 중으로");
    expect(statusChangeLabel("준비 중")).toBe("준비 중으로 변경");
  });

  it("uses 로 without batchim", () => {
    expect(statusChangeLabel("취소")).toBe("취소로 변경");
    expect(statusChangeLabel("결제 완료")).toBe("결제 완료로 변경");
    expect(statusChangeLabel("발송 완료")).toBe("발송 완료로 변경");
    expect(statusChangeLabel("배송 완료")).toBe("배송 완료로 변경");
  });
});
