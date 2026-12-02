import time
import math
from pyengine import *


class platform(script):

    def start(self):
        print(self.Net.role)
        if self.GameObject.Identity.name == 'panA':
            self.buttons = ['z', 'x']
        else:
            self.buttons = ['c', 'v']

    def fixed_update(self):
        if self.Keyboard.is_pressed(self.buttons[0]) and self.GameObject.Visual.position.x < 300:
            self.GameObject.Visual.move(-5, 0)
        if self.Keyboard.is_pressed(self.buttons[1]) and self.GameObject.Visual.position.x > -300:
            self.GameObject.Visual.move(5, 0)
        
