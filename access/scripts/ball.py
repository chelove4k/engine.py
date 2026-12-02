import time
import math
from pyengine import *


class ball(script):

    def start(self):
        self.speed = 0.5
        self.vector = [1, 1]

        self.PanA = self.find_object('n', 'panA')
        self.PanB = self.find_object('n', 'panB')

        print(self.PanA, self.PanB)


    def fixed_update(self):
        self.speed += 0.01
        position =  self.GameObject.Visual.position
        self.GameObject.Visual.move(self.vector[0], self.vector[1])

        if position.x > 180:
            self.vector[0] = -1 * self.speed
        if position.x < -180:
            self.vector[0] = 1 * self.speed
        
        if position.y > 180:
            self.speed = 1
            self.GameObject.Visual.position = Vector2(0, 0)
                    
        if position.y < -180:
            self.speed = 1
            self.GameObject.Visual.position = Vector2(0, 0)


        if self.GameObject.Transform.overlaps(self.PanB):
            self.vector[1] = -1 * self.speed
        if self.GameObject.Transform.overlaps(self.PanA):
            self.vector[1] = 1 * self.speed