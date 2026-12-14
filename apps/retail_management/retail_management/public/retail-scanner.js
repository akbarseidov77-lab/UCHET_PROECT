/* The field captures complete HID scans immediately and sends them in arrival order. */
window.RetailScanner = (() => {
	const storageKey = "retail-scanner-suffix";

	function suffix() {
		try {
			return localStorage.getItem(storageKey) === "Tab" ? "Tab" : "Enter";
		} catch {
			return "Enter";
		}
	}

	function bind(input, handle, { capture = () => null, onError = () => {}, clear = true, serial = true } = {}) {
		let queue = Promise.resolve();
		function submit() {
			const code = input.value.trim();
			const context = capture();
			if (!code) return queue;
			if (clear) input.value = "";
			if (serial) queue = queue.then(() => handle(code, context)).catch(onError);
			else queue = Promise.resolve(handle(code, context)).catch(onError);
			return queue;
		}
		input.addEventListener("keydown", (event) => {
			if (event.isComposing || event.repeat || event.ctrlKey || event.altKey || event.metaKey) return;
			const enter = event.key === "Enter" && !event.shiftKey;
			const tab = event.key === "Tab" && suffix() === "Tab" && !event.shiftKey;
			if (enter || (tab && input.value.trim())) {
				event.preventDefault();
				event.stopPropagation();
				submit();
			}
		});
		submit.idle = () => queue;
		return submit;
	}

	function setSuffix(value) {
		localStorage.setItem(storageKey, value === "Tab" ? "Tab" : "Enter");
	}

	return { bind, suffix, setSuffix };
})();
