import subprocess
import tkinter as tk
from tkinter import ttk, messagebox
import time
import argparse
import sys
import threading
import queue
import re
import os
from tkinter.scrolledtext import ScrolledText


# Approximate shares of total run time, including gaps for stage transitions.
OVERALL_PROGRESS_RANGES = {
    "A3 preparing XML files": (0, 5),
    "B1 initializing homes": (5, 10),
    "B1 baseline simulation": (10, 41),
    "B1 finalizing homes": (41, 45),
    "B2 initializing homes": (45, 50),
    "B2 regulation simulation": (50, 86),
    "B2 finalizing homes": (86, 90),
    "C1 preparing data tables": (90, 94),
    "C4 calculating delay and correlation": (96, 99),
}


def scale_period_progress(percent, index, count):
    return 45 + (55 * index + percent - 45) / count


def windows_job(process):
    """Keep a handle to the simulation process tree for Stop Simulation."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        child = kernel.OpenProcess(0x0100 | 0x0001, False, process.pid)
        if not child:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, child):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(child)
    except OSError:
        kernel.CloseHandle(job)
        raise

    def terminate():
        if not kernel.TerminateJobObject(job, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    return terminate, lambda: kernel.CloseHandle(job)


def pin_to_top(root, on_top):
    if on_top:
        root.attributes("-topmost", True)
    else:
        root.attributes("-topmost", False)


def close_handler(root, sim_running):
    if sim_running:
        messagebox.showinfo("Simulation Running", "The simulation is still running. Please wait for it to finish before closing the monitor.", parent=root)
        return
    else:
        root.destroy()

def bkd_rdr(process, queueue):
    buffer = bytearray()
    while True:
        curr_mess = process.stdout.read(1)

        if curr_mess == b"":
            if buffer:
                queueue.put(buffer.decode(errors="replace"))
                # curr_mess = buffer.decode(errors="replace")
            break
        elif curr_mess == b"\n" or curr_mess == b"\r":
            if buffer:
                # curr_mess = buffer.decode(errors="replace")
                queueue.put(buffer.decode(errors="replace"))
                buffer.clear()
        else:
            buffer.extend(curr_mess)

def make_monitor(cmd_list):
    cmd_list = [cmd_list[0], "-u", *cmd_list[1:]]

    root = tk.Tk()
    root.title("Monitor")
    root.geometry("420x320")

    status = tk.StringVar(root)
    time_remaining = tk.StringVar(root)
    progress = tk.DoubleVar(root)
    overall_progress = tk.DoubleVar(root)
    overall_text = tk.StringVar(root, value="Overall simulation · 0% · ETR estimating...")
    overall_started = None
    period_index = 0
    period_count = 1
    period_label = None
    on_top = tk.BooleanVar(root)
    show_output = tk.BooleanVar(root, value=False)

    # test_steps = 100
    # comp_steps = 0
    # start_time = time.perf_counter()

    sim_running = True

    stop_requested = False
    stop_process = None
    terminate_tree = close_job = None
    notices = []

    progress_pattern = re.compile(
        r"^(?P<description>.+):\s*\d+(?:\.\d+)?%\|[^|]*\|\s*"
        r"(?P<completed>\d+)/(?P<total>\d+)\s*"
        r"\[Elapsed:\s*[^|]+\|\s*ETR:\s*(?P<remaining>[^\]]+)\]"
    )

    def set_overall(percent):
        if percent <= overall_progress.get():
            return
        overall_progress.set(percent)
        seconds = round((time.monotonic() - overall_started) * (100 - percent) / percent)
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        remaining = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
        overall_text.set(f"Overall simulation · {int(percent)}% · ETR {remaining}")

    def stop_simulation():
        nonlocal stop_requested, stop_process

        if not sim_running or sim.poll() is not None or stop_requested:
            return

        try:
            if terminate_tree is not None:
                terminate_tree()
            else:
                stop_process = subprocess.Popen(
                    ["taskkill", "/PID", str(sim.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        except (OSError, AttributeError) as error:
            messagebox.showerror(
                "Unable to stop",
                str(error),
                parent=root,
            )
            return

        stop_requested = True
        stop_button.configure(state="disabled")
        status.set("Stopping simulation...")

    def check_sim():
        nonlocal sim_running
        nonlocal stop_requested, stop_process

        if stop_process is not None:
            stop_code = stop_process.poll()

            if stop_code is None:
                root.after(100, check_sim)
                return

            if stop_code != 0 and sim.poll() is None:
                stop_requested = False
                stop_button.configure(state="normal")
                status.set("Unable to stop - simulation still running")
                messagebox.showerror(
                    "Unable to stop",
                    "Windows could not stop the process tree. "
                    "The simulation is still running.",
                    parent=root,
                )
                stop_process = None
                root.after(100, check_sim)
                return
    
        return_code = sim.poll()

        if return_code is None or reader.is_alive() or not queueue.empty():
            root.after(100, check_sim)
            return

        sim_running = False

        stop_button.configure(state="disabled")

        if stop_requested:
            status.set("Stopped - you can close this window")
            time_remaining.set("Time remaining: stopped")
            overall_text.set(f"Overall simulation · {int(overall_progress.get())}% · Stopped")
            return

        if return_code == 3:
            status.set("Regulation period too short - you can close this window")
            overall_text.set("Simulation stopped before starting")
            time_remaining.set("Time remaining: stopped")
            return

        if return_code == 0:
            overall_progress.set(100)
            if notices:
                overall_text.set("Run finished with notices")
                status.set("Finished with notices - you can close this window")
                show_output.set(True)
                toggle_output()
                messagebox.showwarning("Simulation notices", "\n\n".join(dict.fromkeys(notices)), parent=root)
                return
            overall_text.set("Overall simulation · 100% · Complete")
            status.set("Finished - you can close this window")
            messagebox.showinfo(
                "Simulation complete",
                "The simulation completed successfully.",
                parent=root,
            )
            root.destroy()
        else:
            overall_text.set(f"Overall simulation · {int(overall_progress.get())}% · Failed")
            status.set("Failed - you can close this window")
            show_output.set(True)
            toggle_output()
            messagebox.showerror(
                "Simulation failed",
                f"The process exited with code {return_code}.\n\n"
                "Scroll through the output for the error details.",
                parent=root,
            )

    def update_output():
        nonlocal overall_started, period_index, period_count, period_label
        for _ in range(100):
            try:
                message = queueue.get_nowait()
            except queue.Empty:
                break

            output_text.configure(state="normal")
            if message.startswith("OCHRE_NOTICE|"):
                message = message.split("|", 1)[1]
                notices.append(message)
                if len(notices) == 1 and not show_output.get():
                    show_output.set(True)
                    toggle_output()
            output_text.insert("end", message + "\n")
            output_text.see("end")
            output_text.configure(state="disabled")

            if message.startswith("OCHRE_OVERALL|"):
                if sim_running and not stop_requested:
                    _, percent, stage = message.split("|", 2)
                    if overall_started is None:
                        overall_started = time.monotonic()
                    set_overall(int(percent))
                    status.set(stage)
                    progress.set(0)
                    time_remaining.set("Time remaining: estimating...")
                continue

            if message.startswith("OCHRE_PERIOD|"):
                if sim_running and not stop_requested:
                    _, index, count, percent, period_label, stage = message.split("|", 5)
                    period_index, period_count = int(index), int(count)
                    set_overall(scale_period_progress(int(percent), period_index, period_count))
                    status.set(f"{stage} ({period_label})")
                    progress.set(0)
                    time_remaining.set("Time remaining: estimating...")
                continue

            if message.startswith("STAGE|"):
                if sim_running:
                    status.set(message.split("|", 1)[1])
                    progress.set(0)
                    time_remaining.set("Time remaining: estimating...")
                continue

            match = progress_pattern.search(message.strip())

            if match and sim_running and not stop_requested:
                completed = int(match.group("completed"))
                total = int(match.group("total"))
                remaining = match.group("remaining").strip()

                description = match.group("description").strip()
                if total > 0:
                    fraction = completed / total
                    progress.set(fraction * 100)
                    bounds = OVERALL_PROGRESS_RANGES.get(description)
                    if overall_started is not None and bounds is not None:
                        start, end = bounds
                        percent = start + (end - start) * fraction
                        if period_label is not None:
                            percent = scale_period_progress(percent, period_index, period_count)
                        set_overall(percent)

                time_remaining.set(f"Time remaining: {remaining}")

                stage_status = f"{description}: {completed}/{total}"
                if period_label is not None:
                    stage_status += f" ({period_label})"
                status.set(stage_status)

        root.after(100, update_output)
    # def update():
    #     nonlocal comp_steps, start_time, sim_running
    #     if comp_steps < test_steps:
    #         comp_steps += 1
    #         progress.set((comp_steps / test_steps) * 100)
    #         elapsed_time = time.perf_counter() - start_time
    #         remaining_time = elapsed_time / comp_steps * (test_steps - comp_steps)
    #         time_remaining.set(f"{int(remaining_time // 60):02d}:{int(remaining_time % 60):02d}")
    #         root.after(100, update)
    #     else:
    #         sim_running = False
    #         status.set("Simulation finished — you can close this window")

    # def finish_test():
    #     nonlocal sim_running
    #     sim_running = False
    #     status.set("Finished — you can close this window")

    status.set("Starting simulation...")
    time_remaining.set("Time remaining: estimating...")
    progress.set(0)

    label_status = ttk.Label(root, text="Status:", textvariable=status)
    label_time = ttk.Label(root, text="Time Remaining:", textvariable=time_remaining)
    checkbutton = ttk.Checkbutton(root, text="Pin to Top?", variable=on_top, command=lambda: pin_to_top(root, on_top.get()))

    ttk.Label(root, textvariable=overall_text).pack(pady=(10, 0))
    ttk.Progressbar(root, maximum=100, variable=overall_progress).pack(
        fill="x", padx=10, pady=(4, 8),
    )
    ttk.Label(root, text="Current stage").pack()

    progress_frame = ttk.Frame(root)
    progress_frame.pack(fill="x", padx=10, pady=10)

    prog = ttk.Progressbar(
        progress_frame,
        mode="determinate",
        maximum=100,
        variable=progress,
    )
    prog.pack(side="left", fill="x", expand=True)

    percentage_text = tk.StringVar(root, value="0%")

    percentage_label = ttk.Label(
        progress_frame,
        textvariable=percentage_text,
        width=6,
        anchor="e",
    )
    percentage_label.pack(side="right", padx=(5, 0))


    def update_percentage(*_):
        percentage_text.set(f"{progress.get():.0f}%")


    progress.trace_add("write", update_percentage)

    label_status.pack(padx=10, pady=5)
    label_time.pack(padx=10, pady=5)

    stop_button = ttk.Button(
        root,
        text="Stop Simulation",
        command=stop_simulation,
    )
    stop_button.pack(padx=10, pady=5)

    checkbutton.pack(padx=10, pady=10)

    queueue = queue.Queue()
    # captd_output = tk.StringVar(root)
    # captd_output.set("Waiting for output...")

    # label_output = ttk.Label(root, text="Output:", textvariable=captd_output, wraplength=280)
    output_text = ScrolledText(
        root,
        height=12,
        width=70,
        wrap="word",
        state="disabled",
    )
    # label_output.pack(padx=10, pady=5)

    def toggle_output():
        if show_output.get():
            root.geometry("650x520")
            output_text.pack(
                fill="both",
                expand=True,
                padx=10,
                pady=5,
            )
        else:
            output_text.pack_forget()
            root.geometry("420x320")

    style = ttk.Style(root)
    style.configure(
        "Subtle.TCheckbutton",
        font=("Segoe UI", 8),
        foreground="#777777",
    )
    output_checkbox = ttk.Checkbutton(
        root,
        text="Show output",
        variable=show_output,
        command=toggle_output,
        style="Subtle.TCheckbutton",
    )
    output_checkbox.pack(padx=10, pady=5)


    root.protocol("WM_DELETE_WINDOW", lambda: close_handler(root, sim_running))

    # root.after(3000, finish_test)

    try:
        if os.name == "nt":
            # Use the base executable for the gate. A Windows venv redirector
            # can start its interpreter before we assign the redirector to the job.
            # The gate then holds the actual launcher until job assignment.
            gate = "import subprocess, sys; sys.stdin.buffer.read(1); sys.exit(subprocess.call(sys.argv[1:]))"
            sim = subprocess.Popen(
                [sys._base_executable, "-u", "-c", gate, *cmd_list],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            try:
                terminate_tree, close_job = windows_job(sim)
            except OSError as error:
                queueue.put(f"Windows job unavailable for Stop Simulation: {error}")
            finally:
                sim.stdin.close()
        else:
            sim = subprocess.Popen(cmd_list, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        status.set(f"Error starting simulation: {e}")
        sim_running = False
        stop_button.configure(state="disabled")
    else:
        reader = threading.Thread(
            target=bkd_rdr,
            args=(sim, queueue),
            daemon=True,
        )
        reader.start()
        check_sim()

    update_output()

    try:
        root.mainloop()
    finally:
        if close_job is not None:
            close_job()


def main():
    parser = argparse.ArgumentParser(description="Run a script with a monitor")
    parser.add_argument("--py_exe", default=sys.executable)
    parser.add_argument("--script", required=True)
    parser.add_argument("--workbook")
    parser.add_argument("--output-folder")
    parser.add_argument("--show-plots", "--show_plots", action="store_true")
    parser.add_argument("--params")
    parser.add_argument("--results-file")
    parser.add_argument("--script-args", nargs=argparse.REMAINDER, default=[])
    args = parser.parse_args()

    command = [args.py_exe, args.script]

    if args.workbook:
        command.extend(["--workbook", args.workbook])

    if args.output_folder:
        command.extend(["--output-folder", args.output_folder])
    if args.show_plots:
        command.append("--show-plots")
    if args.params is not None:
        command.extend(["--params", args.params])
    if args.results_file:
        command.extend(["--results-file", args.results_file])
    command.extend(args.script_args)
    make_monitor(command)


if __name__ == "__main__":
    main()
