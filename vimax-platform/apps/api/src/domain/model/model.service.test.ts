import assert from "node:assert/strict";
import { test } from "node:test";
import type { ModelRow } from "../../infrastructure/db/schema.js";
import { redactModel, toModelRecord } from "./model.service.js";

const row: ModelRow = {
  id: "11111111-1111-4111-8111-111111111111",
  tenantId: "default",
  name: "GPT-4o",
  type: "text",
  provider: "openai",
  vendorId: null,
  vendorModelId: "gpt-4o",
  classPath: null,
  baseUrl: "https://api.openai.com/v1",
  apiKey: "sk-live-secret",
  config: {},
  isDefault: 1,
  isEnabled: 1,
  priority: 0,
  createdAt: new Date("2026-11-01T00:00:00Z"),
  updatedAt: new Date("2026-11-01T00:00:00Z"),
};

test("toModelRecord keeps the stored credential for server-side callers", () => {
  const record = toModelRecord(row);

  assert.equal(record.apiKey, "sk-live-secret");
  assert.equal(record.baseUrl, row.baseUrl);
  assert.equal(record.vendorModelId, row.vendorModelId);
});

test("toModelRecord normalizes a missing credential to null", () => {
  assert.equal(toModelRecord({ ...row, apiKey: null }).apiKey, null);
});

test("redactModel strips the credential from API output", () => {
  const output = redactModel(toModelRecord(row));

  assert.equal(output.apiKey, null);
  assert.equal(output.name, row.name);
  assert.ok(!JSON.stringify(output).includes("sk-live-secret"));
});
