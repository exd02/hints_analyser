import pickle
import matplotlib.pyplot as plt

def main():
    with open("run_distribution.pkl", "rb") as f:
        fig = pickle.load(f)
    
    plt.figure(fig.number)
    plt.show()

if __name__ == "__main__":
    main()