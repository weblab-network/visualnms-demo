"""Neighborless switch interfaces labeled as leaves by the recorded classic VisualNMS discovery."""

# The switch owns each Linux interface. The third column is its label in the classic map.
CLASSIC_PORTS = (
    ('SW1', 'eth5', 'SW1_40:Ethernet0/3'),
    ('SW1', 'eth6', 'SW1_40:Ethernet1/2'),
    ('SW1', 'eth7', 'SW1_40:Ethernet1/3'),
    ('SW3', 'eth4', 'SW3_60:Ethernet0/3'),
    ('SW4', 'eth6', 'SW4_70:Ethernet1/2'),
    ('SW4', 'eth7', 'SW4_70:Ethernet1/3'),
)
