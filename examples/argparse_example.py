# import sys
# print(sys.argv)

from argparse import ArgumentParser

parser = ArgumentParser()
parser.add_argument("-c",'--conf')
args = parser.parse_args()
print(args.conf)