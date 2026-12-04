import math

class MovementFilter:
    def __init__(self, movement_threshold=2):
        self.movement_threshold = movement_threshold
        self.last_mouse_position = (0, 0)

    def is_significant_movement(self, x, y):
        dx = abs(x - self.last_mouse_position[0])
        dy = abs(y - self.last_mouse_position[1])
        distance = math.sqrt(dx**2 + dy**2)

        if distance >= self.movement_threshold:
            self.last_mouse_position = (x, y)
            return True
        
        return False