import {
  getAdvancedSearchColumnOrderKey,
  orderSelectedAttributes,
  readAdvancedSearchColumnOrder,
  writeAdvancedSearchColumnOrder,
} from "./AdvancedSearchColumnOrder";

const selectedModelsKey = "advanced_search_column_order:2,10";

beforeEach(() => localStorage.clear());
afterEach(() => vi.restoreAllMocks());

test("restores the same model set in either order and keeps all-model preferences separate", () => {
  localStorage.setItem(selectedModelsKey, JSON.stringify(["Owner", "Status"]));
  writeAdvancedSearchColumnOrder(
    getAdvancedSearchColumnOrderKey([10, 2], true),
    ["Name"],
  );

  const selections = [
    [10, 2],
    [2, 10],
  ];
  for (const modelIds of selections) {
    expect(
      readAdvancedSearchColumnOrder(
        getAdvancedSearchColumnOrderKey(modelIds, false),
      ),
    ).toEqual(["Owner", "Status"]);
  }
  expect(selections).toEqual([
    [10, 2],
    [2, 10],
  ]);
  expect(
    JSON.parse(
      localStorage.getItem("advanced_search_column_order:all") ?? "[]",
    ),
  ).toEqual(["Name"]);
});

test.each([
  "{broken json",
  '{"name":"Owner"}',
  '["Owner",2]',
])("falls back to the default order for an invalid saved value %s", (stored) => {
  localStorage.setItem(selectedModelsKey, stored);

  expect(readAdvancedSearchColumnOrder(selectedModelsKey)).toEqual([]);
});

test("keeps the order of surviving saved columns and appends newly selected columns", () => {
  localStorage.setItem(
    selectedModelsKey,
    JSON.stringify(["Status", "Retired", "Owner", "Status"]),
  );

  const selected = ["Owner", "New", "Status"];
  expect(
    orderSelectedAttributes(
      selected,
      readAdvancedSearchColumnOrder(selectedModelsKey),
    ),
  ).toEqual(["Status", "Owner", "New"]);
});

test("keeps the previously saved order if the browser refuses a write", () => {
  localStorage.setItem(selectedModelsKey, JSON.stringify(["Owner"]));
  vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => {
    throw new DOMException("Storage is full", "QuotaExceededError");
  });

  writeAdvancedSearchColumnOrder(selectedModelsKey, ["Status"]);

  expect(readAdvancedSearchColumnOrder(selectedModelsKey)).toEqual(["Owner"]);
});
