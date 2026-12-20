(() => {
	const { keys, labels, node, call, read, text } = RetailAttendance;
	const root = document.getElementById("attendance-pos");
	const status = root.querySelector("[role=status]");
	const retry = root.querySelector("[data-retry]");
	const inputs = new Map();
	let state,
		pending,
		busy = false,
		editing = false,
		refreshId = 0;
	const buttons = [];

	function render() {
		const editable = state?.editable && !busy && !pending;
		for (const [key, input] of inputs) {
			if (input !== document.activeElement || !editing) input.value = state?.value[key] ?? "";
			input.disabled = !editable;
		}
		for (const button of buttons) {
			button.disabled =
				!editable || (button.dataset.step === "-1" && !(state.value[button.dataset.key] > 0));
		}
		retry.hidden = !pending;
		retry.disabled = busy;
	}
	async function refresh() {
		if (busy || editing || pending) return;
		const request = ++refreshId;
		try {
			const current = await call("attendance", "context");
			if (request !== refreshId || busy || editing || pending) return;
			state = current;
			status.textContent =
				state.reason ||
				(Object.values(state.value).every((value) => value === null)
					? "Данных за сегодня пока нет."
					: "");
			render();
		} catch (error) {
			if (request !== refreshId || busy || editing || pending) return;
			state = null;
			status.textContent = text(error);
			render();
		}
	}
	async function send() {
		if (!pending || busy) return;
		busy = true;
		render();
		let refreshAfter = false;
		try {
			state = await call("attendance", "save", pending, true);
			pending = null;
			status.textContent = "Сохранено за " + state.date + ". " + state.reason;
		} catch (error) {
			status.textContent = text(error);
			if (error.status && error.status < 500 && error.code !== "busy") {
				pending = null;
				refreshAfter = ["stale", "writer", "shift"].includes(error.code);
			} else status.textContent += " Используйте «Повторить сохранение».";
		} finally {
			busy = false;
			render();
			if (refreshAfter) {
				const notice = status.textContent;
				await refresh();
				status.textContent = notice;
			}
		}
	}
	function save(key, value) {
		if (!state?.editable || pending || busy || state.value[key] === value) return;
		const next = { ...state.value, [key]: value };
		refreshId++;
		pending = {
			date: state.date,
			shift: state.shift,
			revision: state.revision,
			value: next,
			key: crypto.randomUUID(),
		};
		send();
	}
	for (const key of keys) {
		const group = node("div");
		group.className = "attendance-counter";
		const label = node("label", labels[key]);
		const input = node("input");
		input.type = "number";
		input.min = 0;
		input.max = 1000000;
		input.step = 1;
		input.placeholder = "—";
		input.id = "attendance-count-" + key;
		label.htmlFor = input.id;
		input.oninput = () => {
			editing = true;
		};
		input.onchange = () => {
			editing = false;
			try {
				save(key, read(input));
			} catch (error) {
				status.textContent = text(error);
				render();
			}
		};
		input.onblur = () => {
			editing = false;
		};
		input.onkeydown = (event) => {
			if (event.key === "Enter") input.blur();
		};
		inputs.set(key, input);
		const controls = node("div");
		for (const [step, title] of [
			[-1, "Уменьшить"],
			[1, "Увеличить"],
		]) {
			const button = node("button", step < 0 ? "−" : "+");
			button.type = "button";
			button.dataset.step = step;
			button.dataset.key = key;
			button.setAttribute("aria-label", title + " · " + labels[key]);
			button.onclick = () => save(key, (state.value[key] ?? 0) + step);
			buttons.push(button);
			controls.append(button);
			if (step < 0) controls.append(input);
		}
		group.append(label, controls);
		root.querySelector(".attendance-counters").append(group);
	}
	retry.onclick = send;
	document.addEventListener("retail-shift-context", refresh);
	document.addEventListener("visibilitychange", () => {
		if (!document.hidden) refresh();
	});
	setInterval(() => {
		if (!document.hidden) refresh();
	}, 20000);
	render();
	refresh();
})();
