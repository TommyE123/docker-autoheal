import { describe, it, expect, vi, afterEach } from "vitest";
import { onlineManager } from "@tanstack/react-query";
import { createQueryClient } from "./queryClient";

afterEach(() => {
  onlineManager.setOnline(true);
});

describe("createQueryClient", () => {
  it("keeps running queries while the browser reports being offline", async () => {
    onlineManager.setOnline(false);
    const queryClient = createQueryClient();
    const queryFn = vi.fn().mockResolvedValue("data");

    queryClient.prefetchQuery({ queryKey: ["offline"], queryFn });

    await vi.waitFor(() => expect(queryFn).toHaveBeenCalledTimes(1));
    queryClient.clear();
  });
});
