"""Контроллер демонстрационного UI.

Класс обязан наследоваться от ``ui_runtime.UIView``.  Имя файла и класса
совпадают с атрибутом ``controller="demo:CounterView"`` в ``demo.ui.html``.
"""

from ui_runtime import UIView


class CounterView(UIView):
    def on_mount(self, view):
        self.count = 0
        self.name = ""

    def on_click(self, element):
        if element.id == "inc":
            self.count += 1
            self.view.set_text("value", str(self.count))
        elif element.id == "dec":
            self.count -= 1
            self.view.set_text("value", str(self.count))
        elif element.id == "submit":
            self._greet()
        elif element.id == "quit":
            self.view.request_close()

    def on_change(self, element, value):
        if element.id == "name":
            self.name = value

    def on_submit(self, element, value):
        if element.id == "name":
            self.name = value
            self._greet()

    def _greet(self):
        if self.name:
            self.view.set_text("hello", f"Привет, {self.name}!")
        else:
            self.view.set_text("hello", "Сначала введите имя")
