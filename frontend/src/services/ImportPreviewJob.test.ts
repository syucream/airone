import { vi } from "vitest";

import {
  fetchImportPreviewPage,
  ImportPreviewFailure,
  waitForImportPreview,
  waitForImportPreviews,
} from "./ImportPreviewJob";

import { ImportPreviewRow } from "components/common/ImportPreview";
import i18n from "i18n/config";
import { JobStatuses } from "services/Constants";

const mockGetJob = vi.fn();
const mockGetImportPreview = vi.fn();

vi.mock("repository/AironeApiClient", () => ({
  aironeApiClient: {
    getJob: (...args: unknown[]) => mockGetJob(...args),
    getImportPreview: (...args: unknown[]) => mockGetImportPreview(...args),
  },
}));

vi.mock("services/Constants", async () => ({
  ...(await vi.importActual<typeof import("services/Constants")>(
    "services/Constants",
  )),
  ImportPreviewParam: { MAX_ROW_COUNT: 200, POLL_INTERVAL_MS: 0 },
}));

describe("waitForImportPreview", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  test("should report progress until the job is done, then read the preview", async () => {
    mockGetJob
      .mockResolvedValueOnce({
        status: JobStatuses.PREPARING,
        text: "Preparing",
      })
      .mockResolvedValueOnce({
        status: JobStatuses.PROCESSING,
        text: "Now previewing... (progress: [    2/   10])",
      })
      .mockResolvedValueOnce({ status: JobStatuses.DONE, text: "" });
    mockGetImportPreview.mockResolvedValue({ rows: [] });

    const onProgress = vi.fn();
    await expect(waitForImportPreview(7, { onProgress })).resolves.toEqual({
      rows: [],
    });

    expect(onProgress).toHaveBeenNthCalledWith(1, "Preparing");
    expect(onProgress).toHaveBeenNthCalledWith(
      2,
      "Now previewing... (progress: [    2/   10])",
    );
    expect(mockGetImportPreview).toHaveBeenCalledWith(7, {
      offset: undefined,
      limit: undefined,
      action: undefined,
    });
  });

  test.each([
    [JobStatuses.ERROR, "変更内容の確認に失敗しました"],
    [JobStatuses.TIMEOUT, "変更内容の確認がタイムアウトしました"],
    [JobStatuses.CANCELED, "変更内容の確認を中止しました"],
  ])("should fail on job status %i", async (status, message) => {
    mockGetJob.mockResolvedValue({ status, text: "" });

    await expect(waitForImportPreview(7)).rejects.toThrow(
      new ImportPreviewFailure(message),
    );
    expect(mockGetImportPreview).not.toHaveBeenCalled();
  });

  test("should report the preview jobs of one file as a single preview", async () => {
    mockGetJob.mockResolvedValue({ status: JobStatuses.DONE, text: "" });
    mockGetImportPreview
      .mockResolvedValueOnce({
        summary: {
          created: 2,
          updated: 0,
          unchanged: 1,
          skipped: 1,
          errored: 0,
          total: 4,
        },
        count: 4,
        truncated: false,
        rows: [{ name: "a" }],
      })
      .mockResolvedValueOnce({
        summary: {
          created: 0,
          updated: 1,
          unchanged: 0,
          skipped: 3,
          errored: 1,
          total: 5,
        },
        count: 5,
        truncated: true,
        rows: [{ name: "b" }],
      });

    // An item import file may cover several models; the user still chose one file.
    const merged = await waitForImportPreviews([1, 2]);

    expect(merged.summary).toEqual({
      created: 2,
      updated: 1,
      unchanged: 1,
      skipped: 4,
      errored: 1,
      total: 9,
    });
    expect(merged.count).toBe(9);
    expect(merged.truncated).toBe(true);
    expect(merged.rows).toEqual([{ name: "a" }, { name: "b" }]);
  });

  test("should stop polling once the caller has abandoned the job", async () => {
    mockGetJob.mockResolvedValue({
      status: JobStatuses.PROCESSING,
      text: "",
    });

    await expect(
      waitForImportPreview(7, { isAbandoned: () => true }),
    ).rejects.toThrow(ImportPreviewFailure);
    expect(mockGetJob).not.toHaveBeenCalled();
  });

  test("reports empty progress for a job without status or text and still reads its preview", async () => {
    mockGetJob
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({ status: JobStatuses.DONE });
    mockGetImportPreview.mockResolvedValue({ rows: [] });
    const onProgress = vi.fn();

    await expect(waitForImportPreview(7, { onProgress })).resolves.toEqual({
      rows: [],
    });

    expect(onProgress).toHaveBeenCalledExactlyOnceWith("");
    expect(mockGetJob).toHaveBeenCalledTimes(2);
  });

  test("does not fetch a finished preview after the caller abandons an active job", async () => {
    mockGetJob
      .mockResolvedValueOnce({
        status: JobStatuses.PROCESSING,
        text: "Preparing rows",
      })
      .mockResolvedValue({ status: JobStatuses.DONE });
    let abandoned = false;

    await expect(
      waitForImportPreview(7, {
        isAbandoned: () => abandoned,
        onProgress: () => {
          abandoned = true;
        },
      }),
    ).rejects.toThrow(new ImportPreviewFailure("変更内容の確認を中止しました"));

    expect(mockGetJob).toHaveBeenCalledExactlyOnceWith(7);
    expect(mockGetImportPreview).not.toHaveBeenCalled();
  });

  describe("English", () => {
    afterEach(async () => {
      await i18n.changeLanguage("ja");
    });

    test.each([
      [JobStatuses.ERROR, "Failed to preview changes"],
      [JobStatuses.TIMEOUT, "Timed out previewing changes"],
      [JobStatuses.CANCELED, "Cancelled previewing changes"],
    ])("should fail on job status %i in English", async (status, message) => {
      await i18n.changeLanguage("en");
      mockGetJob.mockResolvedValue({ status, text: "" });

      await expect(waitForImportPreview(7)).rejects.toThrow(
        new ImportPreviewFailure(message),
      );
      expect(mockGetImportPreview).not.toHaveBeenCalled();
    });

    test("should report a cancelled preview in English", async () => {
      await i18n.changeLanguage("en");
      mockGetJob.mockResolvedValue({
        status: JobStatuses.PROCESSING,
        text: "",
      });

      await expect(
        waitForImportPreview(7, { isAbandoned: () => true }),
      ).rejects.toThrow(
        new ImportPreviewFailure("Cancelled previewing changes"),
      );
    });
  });
});

describe("fetchImportPreviewPage", () => {
  test("requests the filtered page from each job and keeps whole-file counts when one page is empty", async () => {
    mockGetImportPreview.mockReset();
    const row: ImportPreviewRow = {
      index: 4,
      kind: "Item",
      name: "Failed row",
      action: "error",
      reason: "invalid_value",
      changes: [],
      willInvokeTrigger: false,
    };
    mockGetImportPreview
      .mockResolvedValueOnce({
        summary: {
          created: 2,
          updated: 0,
          unchanged: 0,
          skipped: 2,
          errored: 1,
          total: 5,
        },
        count: 3,
        truncated: true,
        rows: [row],
      })
      .mockResolvedValueOnce({
        summary: {
          created: 0,
          updated: 1,
          unchanged: 2,
          skipped: 0,
          errored: 0,
          total: 3,
        },
        count: 0,
        truncated: false,
        rows: [],
      });

    await expect(
      fetchImportPreviewPage([7, 8], {
        action: ["skip", "error"],
        offset: 2,
        limit: 1,
      }),
    ).resolves.toEqual({
      summary: {
        created: 2,
        updated: 1,
        unchanged: 2,
        skipped: 2,
        errored: 1,
        total: 8,
      },
      count: 3,
      truncated: true,
      rows: [row],
    });
    const query = { action: "skip,error", offset: 2, limit: 1 };
    expect(mockGetImportPreview).toHaveBeenCalledTimes(2);
    expect(mockGetImportPreview).toHaveBeenCalledWith(7, query);
    expect(mockGetImportPreview).toHaveBeenCalledWith(8, query);
  });
});
