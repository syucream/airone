/**
 */

import {
  act,
  render,
  screen,
  waitForElementToBeRemoved,
  within,
} from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";

import { TriggerListPage } from "./TriggerListPage";

import { TestWrapper } from "TestWrapper";
import i18n from "i18n/config";
import { editTriggerPath } from "routes/Routes";
import { ACLType } from "services/ACLUtil";
import { ServerContext } from "services/ServerContext";

const server = setupServer(
  // getTriggers
  http.get("http://localhost/trigger/api/v2/", () => {
    return HttpResponse.json({
      count: 2,
      next: null,
      previous: null,
      results: [
        {
          id: 1,
          entity: {
            id: 1,
            name: "test entity1",
            permission: ACLType.Full,
            note: "",
            isToplevel: false,
            attrs: [],
            webhooks: [],
            isolation_rules: [],
            delete_chain_exclude_entities: [],
          },
          actions: [],
          conditions: [],
        },
        {
          id: 2,
          entity: {
            id: 2,
            name: "test entity2",
            permission: ACLType.Full,
            note: "",
            isToplevel: false,
            attrs: [],
            webhooks: [],
            isolation_rules: [],
            delete_chain_exclude_entities: [],
          },
          actions: [],
          conditions: [],
        },
      ],
    });
  }),
);

beforeAll(() => server.listen());

afterEach(() => server.resetHandlers());

afterAll(() => server.close());

describe("TriggerPage", () => {
  test("should match snapshot", async () => {
    // wait async calls and get rendered fragment
    const result = render(<TriggerListPage />, {
      wrapper: TestWrapper,
    });
    await waitForElementToBeRemoved(screen.getByTestId("loading"));

    expect(result).toMatchSnapshot();
  });

  describe("edit and delete buttons", () => {
    const renderTriggers = async (permissions: number[]) => {
      server.use(
        http.get("http://localhost/trigger/api/v2/", () => {
          return HttpResponse.json({
            count: permissions.length,
            next: null,
            previous: null,
            results: permissions.map((permission, index) => ({
              id: index + 1,
              entity: { id: index + 1, name: `entity${index + 1}`, permission },
              actions: [],
              conditions: [],
            })),
          });
        }),
      );
      render(<TriggerListPage />, { wrapper: TestWrapper });
      await waitForElementToBeRemoved(screen.getByTestId("loading"));
    };

    const expectButtons = (triggerId: number, isShown: boolean) => {
      const row = within(
        screen.getByRole("row", { name: `entity${triggerId}` }),
      );
      const editLink = row.queryByRole("link");
      const deleteIcon = row.queryByTestId("DeleteOutlineIcon");
      if (isShown) {
        expect(editLink).toHaveAttribute("href", editTriggerPath(triggerId));
        expect(deleteIcon).toBeInTheDocument();
      } else {
        expect(editLink).not.toBeInTheDocument();
        expect(deleteIcon).not.toBeInTheDocument();
      }
    };

    afterEach(() => {
      vi.restoreAllMocks();
    });

    test("are shown only for triggers of writable entities", async () => {
      await renderTriggers([ACLType.Readable, ACLType.Writable, ACLType.Full]);

      expectButtons(1, false);
      expectButtons(2, true);
      expectButtons(3, true);
    });

    test("are hidden from a read-only user whatever the permission is", async () => {
      vi.spyOn(ServerContext, "getInstance").mockReturnValue({
        user: { isReadonly: true },
      } as unknown as ServerContext);

      await renderTriggers([ACLType.Full]);

      expectButtons(1, false);
    });
  });

  test("renders in English", async () => {
    await act(async () => {
      await i18n.changeLanguage("en");
    });

    render(<TriggerListPage />, {
      wrapper: TestWrapper,
    });
    await waitForElementToBeRemoved(screen.getByTestId("loading"));

    expect(
      screen.getByRole("heading", { name: "Trigger management" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Create new trigger")).toBeInTheDocument();
  });
});
